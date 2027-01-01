"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = require("./helpers/main_page_source").mainPageSource();
const TEMPLATE = fs.readFileSync(path.join(ROOT, "app/templates/index.html"), "utf8");
const STYLES = fs.readFileSync(path.join(ROOT, "app/static/style.css"), "utf8");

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
      if (character === "\\") index += 1;
      else if (character === quote) quote = null;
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
    if (character === "{") depth += 1;
    else if (character === "}") {
      depth -= 1;
      if (depth === 0) return source.slice(start, index + 1);
    }
  }
  assert.fail(`function ${name} must have a complete body`);
}

function loadFunctions(names, context = {}) {
  const sandbox = vm.createContext({ URLSearchParams, ...context });
  const source = names.map((name) => functionSource(APP_SOURCE, name)).join("\n");
  const exports = names.map((name) => `this.__${name} = ${name};`).join("\n");
  vm.runInContext(`${source}\n${exports}`, sandbox, { filename: "enclosure-alias-editor.behavior.js" });
  return Object.fromEntries(names.map((name) => [name, sandbox[`__${name}`]]));
}

function classList(initial = ["hidden"]) {
  const values = new Set(initial);
  return {
    values,
    add(name) { values.add(name); },
    remove(name) { values.delete(name); },
    toggle(name, force) {
      if (force === undefined ? !values.has(name) : force) values.add(name);
      else values.delete(name);
    },
    contains(name) { return values.has(name); },
  };
}

test("alias editor availability excludes snapshots and saved storage views", () => {
  const state = { snapshotMode: false, selectedStorageViewRuntimeId: "", selectedEnclosureId: "enc-a" };
  const { enclosureAliasEditorAvailable } = loadFunctions(["enclosureAliasEditorAvailable"], {
    state,
    getSelectedEnclosureOption: () => ({ id: "enc-a" }),
  });

  assert.equal(enclosureAliasEditorAvailable(), true);
  state.snapshotMode = true;
  assert.equal(enclosureAliasEditorAvailable(), false);
  state.snapshotMode = false;
  state.selectedStorageViewRuntimeId = "saved-view";
  assert.equal(enclosureAliasEditorAvailable(), false);
});

test("alias editor availability excludes virtual enclosures", () => {
  const state = { snapshotMode: false, selectedStorageViewRuntimeId: "" };
  const { enclosureAliasEditorAvailable } = loadFunctions(["enclosureAliasEditorAvailable"], {
    state,
    getSelectedEnclosureOption: () => ({
      id: "virtual-system:system-a",
      kind: "virtual",
    }),
  });

  assert.equal(enclosureAliasEditorAvailable(), false);
});

test("opening and canceling the editor preserves raw context and restores focus", () => {
  let inputFocused = 0;
  let inputSelected = 0;
  let buttonFocused = 0;
  const state = { snapshotMode: false, selectedStorageViewRuntimeId: "", enclosureAliasEditorOpen: false };
  const formClasses = classList();
  const buttonClasses = classList([]);
  const input = {
    value: "",
    focus() { inputFocused += 1; },
    select() { inputSelected += 1; },
  };
  const rawHint = { textContent: "" };
  const button = { classList: buttonClasses, focus() { buttonFocused += 1; } };
  const form = { classList: formClasses };
  const selected = { id: "enc-a::drawer-top", label: "Archive East · Drawer 1-42 (Top)", raw_label: "Dell Drawer 1-42 (Top)", alias: "Archive East" };
  const fns = loadFunctions(
    [
      "currentEnclosureAliasScopeKey",
      "enclosureAliasEditorAvailable",
      "openEnclosureAliasEditor",
      "closeEnclosureAliasEditor",
    ],
    {
      state,
      getSelectedEnclosureOption: () => selected,
      enclosureAliasForm: form,
      enclosureAliasEditButton: button,
      enclosureAliasInput: input,
      enclosureAliasRawHint: rawHint,
    }
  );

  fns.openEnclosureAliasEditor();
  assert.equal(state.enclosureAliasEditorOpen, true);
  assert.equal(input.value, "Archive East");
  assert.equal(rawHint.textContent, "Reported name: Dell Drawer 1-42 (Top)");
  assert.equal(formClasses.contains("hidden"), false);
  assert.equal(buttonClasses.contains("hidden"), true);
  assert.equal(inputFocused, 1);
  assert.equal(inputSelected, 1);

  fns.closeEnclosureAliasEditor(true);
  assert.equal(state.enclosureAliasEditorOpen, false);
  assert.equal(formClasses.contains("hidden"), true);
  assert.equal(buttonClasses.contains("hidden"), false);
  assert.equal(buttonFocused, 1);
});

test("Escape from any alias editor child closes the editor and restores focus", () => {
  let prevented = 0;
  let closed = 0;
  const { handleEnclosureAliasEditorKeydown } = loadFunctions(["handleEnclosureAliasEditorKeydown"], {
    closeEnclosureAliasEditor(restoreFocus) {
      assert.equal(restoreFocus, true);
      closed += 1;
    },
  });

  handleEnclosureAliasEditorKeydown({
    key: "Escape",
    target: { id: "enclosure-alias-clear" },
    preventDefault() { prevented += 1; },
  });
  assert.equal(prevented, 1);
  assert.equal(closed, 1);

  handleEnclosureAliasEditorKeydown({
    key: "Enter",
    target: { id: "enclosure-alias-clear" },
    preventDefault() { prevented += 1; },
  });
  assert.equal(prevented, 1);
  assert.equal(closed, 1);

  assert.match(
    APP_SOURCE,
    /enclosureAliasForm\.addEventListener\("keydown", handleEnclosureAliasEditorKeydown\)/
  );
  assert.doesNotMatch(APP_SOURCE, /enclosureAliasInput\.addEventListener\("keydown"/);
});

test("changing the selected enclosure closes an open alias draft", () => {
  const state = {
    snapshotMode: false,
    selectedStorageViewRuntimeId: "",
    selectedSystemId: "system-a",
    enclosureAliasEditorOpen: false,
    enclosureAliasEditorScopeKey: null,
  };
  const formClasses = classList();
  const buttonClasses = classList([]);
  const form = { classList: formClasses };
  const button = { classList: buttonClasses };
  const input = { value: "", focus() {}, select() {} };
  const rawHint = { textContent: "" };
  let selected = { id: "enc-a", raw_label: "Shelf A", alias: "Archive A" };
  const fns = loadFunctions(
    [
      "currentEnclosureAliasScopeKey",
      "enclosureAliasEditorAvailable",
      "openEnclosureAliasEditor",
      "renderEnclosureAliasEditor",
    ],
    {
      state,
      getSelectedEnclosureOption: () => selected,
      enclosureAliasForm: form,
      enclosureAliasEditButton: button,
      enclosureAliasInput: input,
      enclosureAliasRawHint: rawHint,
    }
  );

  fns.openEnclosureAliasEditor();
  assert.equal(state.enclosureAliasEditorOpen, true);
  selected = { id: "enc-b", raw_label: "Shelf B", alias: null };

  fns.renderEnclosureAliasEditor();

  assert.equal(state.enclosureAliasEditorOpen, false);
  assert.equal(state.enclosureAliasEditorScopeKey, null);
  assert.equal(formClasses.contains("hidden"), true);
  assert.equal(buttonClasses.contains("hidden"), false);
  assert.equal(rawHint.textContent, "Reported name: Shelf B");
});

test("live navigation closes an alias draft before changing selection", () => {
  assert.match(
    APP_SOURCE,
    /systemSelect\.addEventListener\("change",[\s\S]*closeEnclosureAliasEditor\(false\);[\s\S]*state\.selectedSystemId = nextSystemId;/
  );
  assert.match(
    APP_SOURCE,
    /enclosureSelect\.addEventListener\("change",[\s\S]*closeEnclosureAliasEditor\(false\);[\s\S]*state\.selectedEnclosureId =/
  );
});

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

function aliasCompletionFixture() {
  const post = deferred();
  const effects = { statuses: [], rejections: [], refreshes: [], inputFocus: 0, buttonFocus: 0 };
  const state = {
    snapshotMode: false, selectedStorageViewRuntimeId: "",
    selectedSystemId: "system-a", selectedEnclosureId: "enc-a",
    snapshot: { selected_system_id: "system-a", selected_enclosure_id: "enc-a" },
    latestRefreshToken: 0, selectionEpoch: 0, mappingDraftRevision: 0,
    enclosureAliasEditorOpen: false, enclosureAliasEditorScopeKey: null,
    snapshotReuseCache: {
      a: { selected_system_id: "system-a" },
      sibling: { selected_system_id: "system-a" },
      b: { selected_system_id: "system-b" },
    },
  };
  const input = { value: "", focus() { effects.inputFocus += 1; }, select() {} };
  const names = ["currentEnclosureAliasScopeKey", "enclosureAliasEditorAvailable",
    "openEnclosureAliasEditor", "closeEnclosureAliasEditor", "submitEnclosureAlias"];
  const fns = loadFunctions(names, {
    state, enclosureAliasInput: input,
    enclosureAliasForm: { classList: classList() },
    enclosureAliasEditButton: { classList: classList([]), focus() { effects.buttonFocus += 1; } },
    enclosureAliasRawHint: null,
    getSelectedEnclosureOption: () => ({ id: state.selectedEnclosureId, alias: "Original" }),
    currentLiveEnclosureId: () => state.selectedEnclosureId,
    writeBlockedByPolicy: () => false,
    fetchJson: () => post.promise,
    handleWriteRejection: error => effects.rejections.push(error.message),
    setStatus: (message, tone) => effects.statuses.push({ message, tone }),
    refreshSnapshot: async (force, reason, ownsCompletion) => {
      effects.refreshes.push({ force, reason, ownsCompletion });
      state.latestRefreshToken += 1;
    },
  });
  fns.openEnclosureAliasEditor();
  input.value = "Submitted";
  effects.inputFocus = 0;
  return { state, input, effects, post, ...fns };
}

test("owned alias success closes the editor and invalidates only the source system cache", async () => {
  const h = aliasCompletionFixture();
  const pending = h.submitEnclosureAlias();
  h.post.resolve({ ok: true });
  await pending;
  assert.equal(h.state.enclosureAliasEditorOpen, false);
  assert.equal(h.effects.buttonFocus, 1);
  assert.deepEqual(h.effects.statuses, [{ message: "Enclosure name saved.", tone: undefined }]);
  assert.equal(h.effects.refreshes.length, 1);
  assert.equal(h.effects.refreshes[0].force, true);
  assert.deepEqual(Object.keys(h.state.snapshotReuseCache), ["b"]);
});

for (const outcome of ["success", "error"]) {
  for (const successor of ["other-system", "other-enclosure", "return-to-A", "reopened-editor",
    "later-typing", "refresh", "mapping-draft", "saved-view", "cancel", "offline-snapshot"]) {
    test(`stale alias ${outcome} leaves ${successor} ownership untouched`, async () => {
      const h = aliasCompletionFixture();
      const pending = h.submitEnclosureAlias();
      if (["other-system", "other-enclosure", "return-to-A"].includes(successor)) {
        h.closeEnclosureAliasEditor();
        h.state.selectionEpoch += 1;
        h.state.selectedSystemId = successor === "other-system" ? "system-b" : "system-a";
        h.state.selectedEnclosureId = "enc-b";
        if (successor === "return-to-A") {
          h.state.selectionEpoch += 1;
          h.state.selectedEnclosureId = "enc-a";
        }
        h.openEnclosureAliasEditor();
        h.input.value = "Successor draft";
      } else if (successor === "reopened-editor") {
        h.closeEnclosureAliasEditor();
        h.openEnclosureAliasEditor();
        // Even an identical draft belongs to the newer editor visit.
        h.input.value = "Submitted";
      } else if (successor === "later-typing") h.input.value = "Later typing";
      else if (successor === "refresh") h.state.lastPrimaryRefresh = h.state.latestRefreshToken += 1;
      else if (successor === "mapping-draft") {
        h.state.mappingDraftRevision += 1;
        h.state.mappingFormDirty = true;
      } else if (successor === "cancel") h.closeEnclosureAliasEditor();
      else if (successor === "offline-snapshot") h.state.snapshotMode = true;
      else h.state.selectedStorageViewRuntimeId = "saved-chassis";
      const before = { open: h.state.enclosureAliasEditorOpen, value: h.input.value,
        inputFocus: h.effects.inputFocus, buttonFocus: h.effects.buttonFocus };
      if (outcome === "success") h.post.resolve({ ok: true });
      else h.post.reject(new Error("Synthetic alias refusal"));
      await pending;
      assert.deepEqual({ open: h.state.enclosureAliasEditorOpen, value: h.input.value,
        inputFocus: h.effects.inputFocus, buttonFocus: h.effects.buttonFocus }, before);
      assert.deepEqual(h.effects.statuses, []);
      assert.deepEqual(h.effects.rejections, []);
      assert.deepEqual(h.effects.refreshes, []);
      assert.deepEqual(Object.keys(h.state.snapshotReuseCache), outcome === "success" ? ["b"] : ["a", "sibling", "b"]);
    });
  }
}

test("alias readback admission retires when a newer editor opens", async () => {
  const h = aliasCompletionFixture();
  const pending = h.submitEnclosureAlias();
  h.post.resolve({ ok: true });
  await pending;
  const guard = h.effects.refreshes[0].ownsCompletion;
  assert.equal(typeof guard, "function");
  assert.equal(guard(), true);
  h.openEnclosureAliasEditor();
  h.input.value = "Submitted";
  assert.equal(guard(), false);
});

async function aliasReadbackFixture(enabled = true) {
  const inventory = deferred();
  const admitted = deferred();
  const effects = { statuses: [], ui: [], schedules: 0, cancellations: 0, archives: [], focus: 0 };
  const state = {
    snapshotMode: false, selectedStorageViewRuntimeId: "",
    selectedSystemId: "system-a", selectedEnclosureId: "enc-a",
    snapshot: { selected_system_id: "system-a", selected_enclosure_id: "enc-a" },
    latestRefreshToken: 0, refreshesInFlight: 0, selectionEpoch: 0, mappingDraftRevision: 0,
    enclosureAliasEditorOpen: false, enclosureAliasEditorScopeKey: null,
    snapshotReuseCache: { a: { selected_system_id: "system-a" }, b: { selected_system_id: "system-b" } },
    storageViewsRuntimeLoading: true, storageViewsRuntimeError: "successor freshness",
    uiPerf: { enabled, currentRun: null, recentRuns: [], runCounter: 0 },
  };
  const input = { value: "", focus() { effects.focus += 1; }, select() {} };
  const form = { classList: classList() };
  const panel = { classList: classList() };
  const summary = { textContent: "" };
  const recent = { innerHTML: "" };
  const window = { performance: { now: () => 100 } };
  const names = ["currentEnclosureAliasScopeKey", "enclosureAliasEditorAvailable",
    "openEnclosureAliasEditor", "closeEnclosureAliasEditor", "submitEnclosureAlias",
    "readStatus", "refreshSnapshot", "beginUiPerfRun", "archiveUiPerfRun", "buildUiPerfSummary",
    "uiPerfNow", "uiPerfRound", "uiPerfElapsed", "uiPerfReasonLabel", "uiPerfScopeLabel",
    "uiPerfMetricDisplay", "renderUiPerfCard", "renderUiPerfPanel", "syncUiPerfGlobal"];
  const fns = loadFunctions(names, {
    state, window, UI_PERF_HISTORY_LIMIT: 8,
    console: { info: (tag, run) => effects.archives.push(run) },
    uiPerfPanel: panel, uiPerfSummary: summary, uiPerfRecent: recent,
    setTextIfChanged: (element, text) => { element.textContent = text; },
    escapeHtml: value => String(value),
    enclosureAliasInput: input, enclosureAliasForm: form,
    enclosureAliasEditButton: { classList: classList([]), focus() { effects.focus += 1; } },
    enclosureAliasRawHint: null,
    getSelectedEnclosureOption: () => ({ id: state.selectedEnclosureId, alias: "Original" }),
    currentLiveEnclosureId: () => state.selectedEnclosureId,
    writeBlockedByPolicy: () => false,
    fetchJson(url, options) {
      if (options?.method === "POST") {
        assert.match(url, /^\/api\/sas-fabric\/aliases\?/);
        return Promise.resolve({ ok: true });
      }
      assert.match(url, /^\/api\/inventory\?/);
      assert.equal(new URLSearchParams(url.split("?")[1]).get("force"), "true");
      admitted.resolve();
      return inventory.promise;
    },
    handleWriteRejection: () => effects.ui.push("write-rejection"),
    setStatus: (message, tone) => effects.statuses.push({ message, tone }),
    cancelAutoRefreshTimer: () => { effects.cancellations += 1; },
    scheduleAutoRefresh: () => { effects.schedules += 1; },
    refreshStatusMessage: () => "Refreshing...",
    buildSelectionParams: () => new URLSearchParams(),
    applySnapshot(snapshot) { state.snapshot = snapshot; effects.ui.push("apply-snapshot"); },
    invalidateHistoryCaches: () => effects.ui.push("invalidate-history"),
    renderAll: () => effects.ui.push("render-all"),
    renderStorageViewRuntimeStatus: () => effects.ui.push("storage-status"),
    markHistoryCachesStale: () => effects.ui.push("stale-history"),
    renderHistoryPanel: () => effects.ui.push("history-panel"),
    renderHeatmapControls: () => effects.ui.push("heatmap-controls"),
  });
  fns.openEnclosureAliasEditor();
  input.value = "Submitted";
  const pending = fns.submitEnclosureAlias();
  await admitted.promise;
  assert.equal(state.enclosureAliasEditorOpen, false);
  assert.equal(state.refreshesInFlight, 1);
  assert.equal(state.latestRefreshToken, 1);
  assert.equal(effects.cancellations, 1);
  assert.equal(effects.schedules, 0);
  assert.deepEqual(Object.keys(state.snapshotReuseCache), ["b"]);
  if (enabled) {
    assert.equal(state.uiPerf.currentRun.reason, "enclosure-alias");
    assert.equal(state.uiPerf.currentRun.status, "running");
    assert.match(recent.innerHTML, /running/);
  }
  return { state, input, effects, inventory, pending, form, summary, recent, window, ...fns };
}

function readbackUiState(h) {
  return {
    snapshot: h.state.snapshot, statuses: [...h.effects.statuses], ui: [...h.effects.ui],
    loading: h.state.storageViewsRuntimeLoading, error: h.state.storageViewsRuntimeError,
    draft: h.input.value, open: h.state.enclosureAliasEditorOpen,
    formHidden: h.form.classList.contains("hidden"), focus: h.effects.focus,
    token: h.state.latestRefreshToken,
  };
}

for (const retirement of ["reopened-editor", "later-typing"]) {
  test(`retired alias readback failure archives its active performance run after ${retirement}`, async () => {
    const h = await aliasReadbackFixture();
    const run = h.state.uiPerf.currentRun;
    if (retirement === "reopened-editor") h.openEnclosureAliasEditor();
    h.input.value = "Successor draft";
    const before = readbackUiState(h);
    h.inventory.reject(new Error("Synthetic inventory refusal"));
    await h.pending;
    assert.deepEqual(readbackUiState(h), before, "retired failures must not publish into successor UI");
    assert.equal(h.state.refreshesInFlight, 0);
    assert.equal(h.effects.schedules, 1);
    assert.equal(run.status, "superseded", "retired readback must not leave its own run running");
    assert.equal(h.state.uiPerf.currentRun, null);
    assert.equal(h.state.uiPerf.recentRuns.length, 1);
    assert.equal(h.state.uiPerf.recentRuns[0].id, run.id);
    assert.equal(h.state.uiPerf.recentRuns[0].status, "superseded");
    assert.equal(h.state.uiPerf.recentRuns[0].error, null);
    assert.equal(h.effects.archives.length, 1);
    assert.equal(h.window.__JBOD_UI_PERF.current, null);
    assert.match(h.recent.innerHTML, /superseded/);
    assert.doesNotMatch(h.recent.innerHTML, /running|Synthetic inventory refusal/);
  });
}

test("retired alias readback failure with instrumentation disabled leaves successor UI untouched", async () => {
  const h = await aliasReadbackFixture(false);
  h.openEnclosureAliasEditor();
  h.input.value = "Successor draft";
  const before = readbackUiState(h);
  h.inventory.reject(new Error("Synthetic inventory refusal"));
  await h.pending;
  assert.deepEqual(readbackUiState(h), before);
  assert.equal(h.state.uiPerf.currentRun, null);
  assert.equal(h.state.uiPerf.recentRuns.length, 0);
  assert.equal(h.effects.archives.length, 0);
  assert.equal(h.state.refreshesInFlight, 0);
  assert.equal(h.effects.schedules, 1);
});

test("owned alias readback failure archives an error and reports inventory freshness", async () => {
  const h = await aliasReadbackFixture();
  const run = h.state.uiPerf.currentRun;
  h.inventory.reject(new Error("Synthetic inventory refusal"));
  await h.pending;
  assert.equal(h.state.uiPerf.currentRun, null);
  assert.equal(run.status, "error");
  assert.equal(h.state.uiPerf.recentRuns.length, 1);
  assert.equal(h.state.uiPerf.recentRuns[0].error, "Synthetic inventory refusal");
  assert.equal(h.effects.archives.length, 1);
  assert.deepEqual(h.effects.statuses.at(-1), { message: "Refresh failed: Synthetic inventory refusal", tone: "error" });
  assert.deepEqual(h.effects.ui, ["storage-status", "stale-history", "history-panel", "heatmap-controls"]);
  assert.equal(h.state.storageViewsRuntimeLoading, false);
  assert.match(h.state.storageViewsRuntimeError, /Inventory refresh failed/);
  assert.match(h.recent.innerHTML, /error: Synthetic inventory refusal/);
  assert.equal(h.state.refreshesInFlight, 0);
  assert.equal(h.effects.schedules, 1);
});

test("retired alias readback success archives as superseded without applying its snapshot", async () => {
  const h = await aliasReadbackFixture();
  h.openEnclosureAliasEditor();
  const before = readbackUiState(h);
  h.inventory.resolve({ selected_system_id: "stale-system" });
  await h.pending;
  assert.deepEqual(readbackUiState(h), before);
  assert.equal(h.state.uiPerf.currentRun, null);
  assert.equal(h.state.uiPerf.recentRuns.length, 1);
  assert.equal(h.state.uiPerf.recentRuns[0].status, "superseded");
  assert.equal(h.effects.archives.length, 1);
  assert.equal(h.state.refreshesInFlight, 0);
  assert.equal(h.effects.schedules, 1);
});

for (const outcome of ["failure", "success"]) {
  test(`retired alias readback ${outcome} preserves a newer active performance run`, async () => {
    const h = await aliasReadbackFixture();
    h.openEnclosureAliasEditor();
    h.input.value = "Successor draft";
    const successor = h.beginUiPerfRun("manual-refresh", { systemId: "system-b", enclosureId: "enc-b" });
    const before = readbackUiState(h);
    const perfBefore = JSON.stringify(h.window.__JBOD_UI_PERF);
    const panelBefore = { summary: h.summary.textContent, recent: h.recent.innerHTML };
    assert.equal(h.effects.archives.length, 1, "beginning the successor already retired the alias run");
    if (outcome === "failure") h.inventory.reject(new Error("Synthetic inventory refusal"));
    else h.inventory.resolve({ selected_system_id: "stale-system" });
    await h.pending;
    assert.deepEqual(readbackUiState(h), before);
    assert.equal(h.state.uiPerf.currentRun, successor);
    assert.equal(successor.status, "running");
    assert.equal(h.state.uiPerf.recentRuns.length, 1, "do not archive either run again");
    assert.equal(h.effects.archives.length, 1);
    assert.equal(JSON.stringify(h.window.__JBOD_UI_PERF), perfBefore);
    assert.deepEqual({ summary: h.summary.textContent, recent: h.recent.innerHTML }, panelBefore);
    assert.equal(h.state.refreshesInFlight, 0);
    assert.equal(h.effects.schedules, 1);
  });
}

test("a newer alias submission owns completion even with an identical draft", async () => {
  const h = aliasCompletionFixture();
  const first = h.submitEnclosureAlias();
  const second = h.submitEnclosureAlias();
  h.post.resolve({ ok: true });
  await Promise.all([first, second]);
  assert.equal(h.effects.buttonFocus, 1);
  assert.equal(h.effects.statuses.length, 1);
  assert.equal(h.effects.refreshes.length, 1);
});

test("owned alias success does not force-refresh an already dirty mapping form", async () => {
  const h = aliasCompletionFixture();
  h.state.mappingFormDirty = true;
  const pending = h.submitEnclosureAlias();
  h.post.resolve({ ok: true });
  await pending;
  assert.equal(h.state.enclosureAliasEditorOpen, false);
  assert.equal(h.effects.statuses[0].message, "Enclosure name saved.");
  assert.deepEqual(h.effects.refreshes, []);
  assert.equal(h.state.mappingFormDirty, true);
  assert.deepEqual(Object.keys(h.state.snapshotReuseCache), ["b"]);
});

test("blank submit clears the base enclosure alias and refreshes the live snapshot", async () => {
  const requests = [];
  let refreshed = 0;
  let closed = 0;
  const state = {
    snapshotMode: false,
    selectedStorageViewRuntimeId: "",
    selectedSystemId: "system-a",
    selectedEnclosureId: "enc-a::drawer-top",
    enclosureAliasEditorOpen: true,
    enclosureAliasEditorScopeKey: JSON.stringify(["system-a", "enc-a"]),
  };
  const { submitEnclosureAlias } = loadFunctions(["submitEnclosureAlias", "currentEnclosureAliasScopeKey", "enclosureAliasEditorAvailable"], {
    state,
    enclosureAliasInput: { value: "   " },
    getSelectedEnclosureOption: () => ({ id: "enc-a::drawer-top" }),
    currentLiveEnclosureId: () => "enc-a::drawer-top",
    fetchJson: async (url, options) => {
      requests.push({ url, options });
      return { ok: true, cleared: true };
    },
    writeBlockedByPolicy: () => false,
    closeEnclosureAliasEditor() { closed += 1; },
    async refreshSnapshot(force) {
      assert.equal(force, true);
      refreshed += 1;
    },
    setStatus() {},
  });

  await submitEnclosureAlias({ preventDefault() {} });

  assert.equal(requests.length, 1);
  const [request] = requests;
  assert.match(request.url, /^\/api\/sas-fabric\/aliases\?/);
  const params = new URLSearchParams(request.url.split("?", 2)[1]);
  assert.equal(params.get("system_id"), "system-a");
  assert.equal(params.get("enclosure_id"), "enc-a::drawer-top");
  assert.equal(request.options.method, "POST");
  assert.deepEqual(JSON.parse(request.options.body), {
    object_id: "enc-a",
    object_kind: "enclosure",
    label: null,
    scope: "system",
  });
  assert.equal(closed, 1);
  assert.equal(refreshed, 1);
});

test("a rejected alias write reports the server detail and keeps the editor open", async () => {
  const statuses = [];
  const rejections = [];
  let focused = 0;
  let closed = 0;
  let refreshed = 0;
  const state = {
    snapshotMode: false,
    selectedStorageViewRuntimeId: "",
    selectedSystemId: "system-a",
    selectedEnclosureId: "enc-a",
    enclosureAliasEditorOpen: true,
    enclosureAliasEditorScopeKey: JSON.stringify(["system-a", "enc-a"]),
    writePolicy: { enabled: true, mode: "basic", reason: "" },
  };
  const { submitEnclosureAlias, writeBlockedByPolicy, writePolicyAllowsWrites, writePolicyReason } = loadFunctions(
    ["submitEnclosureAlias", "currentEnclosureAliasScopeKey", "enclosureAliasEditorAvailable", "writeBlockedByPolicy", "writePolicyAllowsWrites", "writePolicyReason"],
    {
      state,
      enclosureAliasInput: { value: "Archive East", focus() { focused += 1; } },
      getSelectedEnclosureOption: () => ({ id: "enc-a" }),
      currentLiveEnclosureId: () => "enc-a",
      fetchJson: async () => {
        const denied = new Error("Main UI authentication required.");
        denied.status = 401;
        denied.detail = "Main UI authentication required.";
        throw denied;
      },
      handleWriteRejection(error) {
        rejections.push(error);
        state.writePolicy = { enabled: false, mode: "basic", reason: error.detail };
        return true;
      },
      closeEnclosureAliasEditor() { closed += 1; },
      async refreshSnapshot() { refreshed += 1; },
      setStatus(message, tone) { statuses.push({ message, tone }); },
    }
  );

  await submitEnclosureAlias({ preventDefault() {} });

  assert.equal(rejections.length, 1);
  assert.equal(rejections[0].status, 401);
  assert.deepEqual(statuses, [{ message: "Main UI authentication required.", tone: "error" }]);
  assert.equal(focused, 1);
  assert.equal(closed, 0);
  assert.equal(refreshed, 0);

  // The next attempt is refused before any request is sent.
  await submitEnclosureAlias({ preventDefault() {} });
  assert.equal(rejections.length, 1);
  assert.equal(statuses.length, 2);
  assert.equal(statuses[1].message, "Main UI authentication required.");
  assert.equal(writePolicyAllowsWrites(), false);
  assert.equal(writeBlockedByPolicy(), true);
  assert.equal(writePolicyReason(), "Main UI authentication required.");
});

test("remove-name control asks first, then clears the draft and submits the clear operation", async () => {
  const input = { value: "Archive East" };
  const scope = "shelf-a";
  let submissions = 0;
  const questions = [];
  const { clearEnclosureAlias } = loadFunctions(["clearEnclosureAlias"], {
    enclosureAliasInput: input,
    enclosureAliasClear: null,
    currentEnclosureAliasScopeKey: () => scope,
    async submitEnclosureAlias() { submissions += 1; },
    confirmActionDialog: async (_title, message) => { questions.push(message); return true; },
  });

  await clearEnclosureAlias();

  assert.equal(questions.length, 1);
  assert.match(questions[0], /Remove this enclosure name\?/);
  assert.equal(input.value, "");
  assert.equal(submissions, 1);
  assert.match(TEMPLATE, /id="enclosure-alias-clear"[^>]*>Remove name</);
});

test("declining the remove-name question keeps the draft and saves nothing", async () => {
  const input = { value: "Archive East" };
  const scope = "shelf-a";
  let submissions = 0;
  const { clearEnclosureAlias } = loadFunctions(["clearEnclosureAlias"], {
    enclosureAliasInput: input,
    enclosureAliasClear: null,
    currentEnclosureAliasScopeKey: () => scope,
    async submitEnclosureAlias() { submissions += 1; },
    confirmActionDialog: async () => false,
  });

  await clearEnclosureAlias();

  assert.equal(input.value, "Archive East");
  assert.equal(submissions, 0);
});

test("a name question answered after the page moved to another shelf removes nothing", async () => {
  const input = { value: "Archive East" };
  let scope = "shelf-a";
  let submissions = 0;
  const { clearEnclosureAlias } = loadFunctions(["clearEnclosureAlias"], {
    enclosureAliasInput: input,
    enclosureAliasClear: null,
    currentEnclosureAliasScopeKey: () => scope,
    async submitEnclosureAlias() { submissions += 1; },
    confirmActionDialog: async () => { scope = "shelf-b"; return true; },
  });

  await clearEnclosureAlias();

  assert.equal(input.value, "Archive East");
  assert.equal(submissions, 0);
});

test("multi-enclosure live title prefers the selected option label", () => {
  const state = { snapshot: { selected_system_label: "System A", enclosures: [{ id: "enc-a" }, { id: "enc-b" }], layout_slot_count: 1 } };
  const { buildViewProfile } = loadFunctions(["buildViewProfile"], {
    state,
    getSelectedStorageViewRuntime: () => null,
    getSelectedProfile: () => ({ id: "profile", label: "Profile", panel_title: "Raw Profile Title", slot_layout: [[0]] }),
    getSelectedSystemOption: () => ({ label: "System A" }),
    getSelectedEnclosureOption: () => ({ id: "enc-b", label: "Archive East" }),
    currentLiveEnclosureLabel: () => "Archive East",
    activeLayoutRows: () => [[0]],
    countLayoutSlots: () => 1,
  });

  assert.equal(buildViewProfile().enclosureTitle, "Archive East");
});

test("virtual inventory uses system-scoped disk copy without physical profile orientation", () => {
  const state = {
    snapshot: {
      selected_system_label: "System A",
      enclosures: [{ id: "virtual-system:system-a", label: "System disk inventory (virtual)", kind: "virtual" }],
      layout_slot_count: 2,
    },
  };
  const { buildViewProfile } = loadFunctions(["buildViewProfile"], {
    state,
    getSelectedStorageViewRuntime: () => null,
    getSelectedProfile: () => ({
      id: "supermicro-cse-946-top-60",
      label: "Supermicro 60 Bay",
      summary: "Physical top-loading chassis",
      panel_title: "60-Bay Chassis",
      edge_label: "System front",
      face_style: "top-loader",
      latch_edge: "top",
      slot_layout: [Array.from({ length: 60 }, (_, index) => index)],
    }),
    getSelectedSystemOption: () => ({ label: "System A" }),
    getSelectedEnclosureOption: () => state.snapshot.enclosures[0],
    currentLiveEnclosureLabel: () => "System disk inventory (virtual)",
    activeLayoutRows: () => [[0, 1]],
    countLayoutSlots: () => 2,
  });

  const profile = buildViewProfile();

  assert.equal(profile.profileId, null);
  assert.equal(profile.profileLabel, null);
  assert.equal(profile.eyebrow, "System A / All disks");
  assert.match(profile.summary, /disks on this system/i);
  assert.match(profile.summary, /not physical bays/i);
  assert.equal(profile.enclosureTitle, "System disk inventory (virtual)");
  assert.equal(profile.edgeLabel, "Not a physical layout");
  assert.equal(profile.faceStyle, "generic");
  assert.equal(profile.latchEdge, "bottom");
  assert.deepEqual(profile.slotLayout, [[0, 1]]);
  assert.equal(profile.slotCount, 2);
});

test("template and stylesheet expose an accessible inline alias editor", () => {
  assert.match(TEMPLATE, /id="enclosure-alias-edit-button"/);
  // #1110: the name contains the visible "Rename".
  assert.match(TEMPLATE, /aria-label="Rename enclosure"/);
  assert.match(TEMPLATE, /id="enclosure-alias-form"/);
  assert.match(TEMPLATE, /id="enclosure-alias-input"/);
  assert.match(TEMPLATE, /id="enclosure-alias-clear"/);
  assert.match(TEMPLATE, /id="enclosure-alias-raw-hint"/);
  assert.match(STYLES, /\.enclosure-alias-editor/);
  assert.match(STYLES, /\.enclosure-alias-edit-button:focus-visible/);
  const mobileBoundary = STYLES.indexOf("@media (max-width: 640px)");
  assert.notEqual(mobileBoundary, -1);
  assert.match(STYLES.slice(0, mobileBoundary), /\.enclosure-alias-editor-row\s*\{[^}]*flex-wrap:\s*wrap;/s);
  assert.match(TEMPLATE, /class="meta-card meta-select-card enclosure-select-card"/);
  assert.match(TEMPLATE, /class="meta-card meta-select-card system-select-card"/);
  assert.match(STYLES, /\.system-select-card\s*\{[^}]*flex:\s*1 1 14rem;/s);
  assert.match(STYLES, /\.enclosure-select-card\s*\{[^}]*flex:\s*1 1 24rem;/s);
});

test("inside another page the browser itself asks, otherwise the page's own dialog", async () => {
  for (const framed of [true, false]) {
    const asked = [];
    const own = {};
    const window = { self: own, top: framed ? {} : own, confirm: (message) => { asked.push(message); return true; } };
    const context = vm.createContext({ window, confirmActionDialogEl: null, confirmActionConfirm: null, confirmActionCancel: null });
    const confirmActionDialog = vm.runInContext(`(${functionSource(APP_SOURCE, "confirmActionDialog")})`, context);
    // Without the dialog in the page, nothing is confirmed.
    assert.equal(await confirmActionDialog("Remove name?", "Really?"), framed);
    assert.deepEqual(asked, framed ? ["Really?"] : []);
  }
});
