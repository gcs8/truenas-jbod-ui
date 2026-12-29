"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");
const root = path.resolve(__dirname, "../..");
const source = require("./helpers/main_page_source").mainPageSource();
const helperText = fs.readFileSync(path.join(__dirname, "refresh_races.test.js"), "utf8");
const helpers = vm.createContext({ assert });
vm.runInContext(helperText.slice(helperText.indexOf("function functionSource("), helperText.indexOf("function loadFunction(")), helpers);
function load(names, context) {
  // These tests exercise scope and completion after grant admission.
  context.ledBootstrapWriteReason = () => "";
  context.detailLedControls ||= {getBoundingClientRect: () => ({top: -1})};
  context.showLightNotice ||= () => {};
  vm.createContext(context);
  vm.runInContext(["readStatus", ...names].map(name => helpers.functionSource(source, name)).join("\n"), context);
  return context;
}
function deferred() { let resolve, reject; const promise = new Promise((a,b) => { resolve=a; reject=b; }); return {promise,resolve,reject}; }
const guardNames = ["currentUiScopeKey", "isSelectedBay", "inventoryScopeMatchesSelection", "captureMutationContext", "mutationContextIsCurrent", "finishMutationContext", "getSelectedLiveSlot"];

// A lost response can follow a successful write. Exercise the real action,
// request and inventory readback, including a body that ignores cancellation.
for (const [action, failure] of [["sendLedAction"], ["saveMapping"],
  ["sendLedAction", new DOMException("Connection closed", "AbortError")], ["saveMapping", new TypeError("Failed to fetch")]]) {
  test(`${action} ${failure?.name || "timeout"}: a lost answer is not a refusal and never replays the write`, async () => {
    const slot = { slot: 0, slot_label: "00", led_supported: true, identify_active: false };
    const state = {
      snapshot: { selected_system_id: "a", selected_enclosure_id: "one", slots: [slot] },
      selectedSystemId: "a", selectedEnclosureId: "one", selectedSlot: 0, latestRefreshToken: 1,
      mappingFormDirty: true, mappingFormScopeKey: "a|one||0", mappingFormBaseRevision: "r",
      refreshesInFlight: 0, sasFabric: {}, history: {},
    };
    const calls = [], status = [];
    let tick, signal;
    const current = { ...state.snapshot, slots: [{ ...slot, identify_active: true }] };
    const c = load([...guardNames, "cloneJsonValue", "mappingFormScopeKey", action,
      "sendScopedRequest", "fetchJson", "refreshSnapshot", "checkChange", "retryBusyRead"], {
      state, URLSearchParams, AbortController, document: { hidden: false }, statusText: { dataset: {} },
      setInterval(fn) { tick = fn; return 1; }, clearInterval() { tick = null; },
      getSlotById: () => slot, mappingForm: {}, FormData: class { get() { return "draft"; } },
      writeBlockedByPolicy: () => false, handleWriteRejection() {}, readUiAuthenticatedHeaders: () => ({}),
      buildScopedUrl: url => url, buildSelectionParams: () => new URLSearchParams(),
      setStatus(message) { status.push(message); }, cancelAutoRefreshTimer() {}, beginUiPerfRun() {},
      applySnapshot(value) { state.snapshot = value; }, invalidateHistoryCaches() {}, renderAll() {},
      fetchStorageViewRuntime() {}, waitForNextPaint() {}, renderUiPerfPanel() {}, refreshHistoryStatus: async () => {},
      completeUiPerfHistory() {}, setUiPerfSmartPending() {}, candidateSlotsForSmartPrefetch: () => [],
      currentSmartPrefetchScopeKey() {}, scheduleSmartPrefetch() {}, ensureHeatmapData() {}, maybeFinalizeUiPerfRun() {},
      scheduleAutoRefresh() {}, BUSY_READ_RETRY_LIMIT: 3, waitMs() {},
      async fetch(url, options) {
        calls.push([options.method || "GET", url]);
        if (!options.method) return { ok: true, json: async () => current };
        signal = options.signal;
        if (failure) throw failure;
        return { ok: true, json: () => new Promise(() => {}) };
      },
    });
    require("./helpers/page_request")(c);
    const work = c[action](action === "saveMapping" ? { preventDefault() {} } : "IDENTIFY");
    await new Promise(resolve => setImmediate(resolve));
    if (!failure) {
      c.document.hidden = true;
      for (let i = 0; i < 1800; i++) tick();
      c.document.hidden = false;
      for (let i = 0; i < 29; i++) tick();
      assert.doesNotMatch(c.statusText.textContent || "", /Still waiting/);
      tick();
      assert.equal(c.statusText.textContent, "Still waiting for the server...");
      const limit = action === "sendLedAction" ? 120 : 900;
      for (let i = 30; i < limit - 1; i++) tick();
      assert.equal(calls.length, 1);
      tick();
      await new Promise(resolve => setImmediate(resolve));
    }
    assert.match(status.at(-1), /result unknown/i);
    assert.doesNotMatch(status.at(-1), /failed|could not change/i);
    await work;
    if (!failure) assert.equal(signal.aborted, true);
    assert.equal(tick, null);
    assert.equal(calls.length, 2);
    assert.equal(calls[0][0], "POST");
    assert.deepEqual(calls[1], ["GET", "/api/inventory?force=false"]);
    assert.equal(state.snapshot, current);
    assert.equal(Object.values(state.mutationResults)[0].succeeded, null);
    assert.equal(state.mappingFormDirty, true);
    assert.equal(state.mappingFormBaseRevision, "r");
    assert.equal(state.refreshesInFlight, 0);
  });
}


test("explicit enclosure cache miss never borrows or relabels another shelf", () => {
  const state = { snapshotReuseCache: {} }; let applied;
  const c = load(["cloneJsonValue", "snapshotReuseCacheKey", "snapshotHasTrustedTopology", "rememberReusableSnapshot", "findReusableSnapshot", "applyReusableSnapshot"], {state, applySnapshot(s) { applied=s; }, renderAll() {}});
  c.rememberReusableSnapshot({selected_system_id:"a", selected_enclosure_id:"shelf-a", slots:[{serial:"SYNTHETIC-A"}]});
  assert.equal(c.applyReusableSnapshot("a", "shelf-b"), false);
  assert.equal(applied, undefined);
  assert.equal(c.findReusableSnapshot("a", "shelf-b"), null);
  assert.equal(c.applyReusableSnapshot("a", "shelf-a"), true);
  assert.equal(applied.slots[0].serial, "SYNTHETIC-A");
});

for (const action of ["saveMapping", "clearMapping", "importMappingsFromFile"]) {
  for (const transition of ["system", "enclosure", "refresh-epoch", "slot", "draft", "same"]) {
    test(`${action} completion respects ${transition}`, async () => {
      const pending = deferred();
      const state = { snapshotMode:false, snapshot:{selected_system_id:"a",selected_enclosure_id:"one"}, selectedSystemId:"a", selectedEnclosureId:"one", selectedSlot:0, latestRefreshToken:1, mappingDraftRevision:0, mappingFormDirty:true, snapshotReuseCache:{}, mappingFormScopeKey:"a|one||0", mappingFormBaseRevision:"r" };
      let applied = 0, requests = 0, reloads = 0;
      const context = {
        state, URLSearchParams, mappingForm: {}, FormData: class { get() { return "draft"; } },
        clearMappingButton: null, importMappingsButton: null, confirmActionDialog: async () => true, mappingImportFile: { value: "" },
        mappingImportUnavailableReason: () => "", mappingImportPreviewMessage: () => "confirm",
        writeBlockedByPolicy: () => false,
        getSlotById: () => ({ slot: 0, slot_label: "00", mapping_revision: "r", mapping_clear_revision: "r" }),
        setStatus() {}, handleWriteRejection() {},
        async sendScopedRequest(url) {
          requests++;
          return url.endsWith("preview") ? { revision: "r" } : pending.promise;
        },
        applySnapshot() { applied++; }, refreshSnapshot() { reloads++; },
        invalidateHistoryCaches() {}, invalidateSmartRequests() {}, resetSasFabricData() {},
        fetchStorageViewRuntime() {}, fetchSasFabric() {}, renderScopeAvailability() {},
        renderAll() {}, scheduleSmartPrefetch() {},
      };
      const c = load([...guardNames, "applyMappingChangeSnapshot", "mappingFormScopeKey", action], context);
      const args = action === "saveMapping" ? [{preventDefault(){}}] : action === "importMappingsFromFile" ? [{name:"synthetic.json",text:async()=>"{}"}] : ["IDENTIFY"];
      const run=c[action](...args);
      await new Promise(resolve=>setImmediate(resolve));
      if (transition === "system") state.selectedSystemId="b";
      if (transition === "enclosure") state.selectedEnclosureId="two";
      if (transition === "refresh-epoch") state.latestRefreshToken++;
      if (transition === "slot") state.selectedSlot=1;
      if (transition === "draft") state.mappingDraftRevision++;
      pending.resolve({snapshot:{selected_system_id:"a",selected_enclosure_id:"one"}, imported:1});
      await run;
      assert.ok(requests > 0);
      assert.equal(applied, transition === "same" ? 1 : 0);
      assert.equal(reloads, ["refresh-epoch", "slot", "draft"].includes(transition) ? 1 : 0);
      // A refresh that ran in between leaves the saved form saved, not edited.
      if (transition === "refresh-epoch") assert.equal(state.mappingFormDirty, false);
      else if (transition !== "same") assert.equal(state.mappingFormScopeKey,"a|one||0");
    });
  }
}

for (const initial of [
  ...["unknown", "unmapped", "empty", "fault", "healthy"].map(non_identify_state => ({
    state: "identify", present: false, non_identify_state, state_before_identify: "healthy", expected: non_identify_state,
  })),
  {state: "healthy", present: true},
  {state: "fault", present: true},
  {state: "empty", present: false},
  {state: "unknown", present: true},
  {state: "unmapped", present: false},
  {state: "identify", present: true, health: "FAULTED", expected: "fault"},
  {state: "identify", present: true, health: "ONLINE", expected: "unknown"},
  {state: "identify", present: false, health: "CRITICAL", expected: "fault"},
  {state: "identify", present: true, health: "Noncritical", expected: "unknown"},
  ...[undefined, null, "identify", "bogus", false, {}, []].map(non_identify_state => ({
    state: "identify", present: false, non_identify_state, state_before_identify: "identify", expected: "unknown",
  })),
  {state: "identify", present: false, raw_status: {present: false, status: "Critical"}, expected: "empty"},
  {state: "identify", present: true, non_identify_state: "identify", state_before_identify: "unmapped", expected: "unmapped"},
  {state: "identify", present: true, raw_status: {ses_fault_sensed: true}, expected: "fault"},
  {state: "identify", present: true, raw_status: {state: "Fault"}, expected: "fault"},
]) {
  test(`locate state readback restores ${initial.expected || initial.state}`, async () => {
    const slot = {slot: 0, slot_label: "00", led_supported: true, identify_active: initial.state === "identify", ...initial};
    const state = {
      snapshotMode: false, snapshot: {selected_system_id: "a", selected_enclosure_id: "one", slots: [slot]},
      selectedSystemId: "a", selectedEnclosureId: "one", selectedSlot: 0,
      latestRefreshToken: 1, selectionEpoch: 0, mappingDraftRevision: 0,
      snapshotReuseCache: {}, mutationsInFlight: {}, mutationResults: {},
    };
    let active = true;
    const c = load(["cloneJsonValue", "snapshotReuseCacheKey", "snapshotUpdatedMs", ...guardNames, "sendLedAction"], {
      state, URLSearchParams, writeBlockedByPolicy: () => false, getSlotById: () => state.snapshot.slots[0],
      setStatus() {}, renderAll() {}, handleWriteRejection() {}, locateLightSourceLabel: () => "synthetic enclosure",
      sendScopedRequest: async () => ({ok: true, slot: 0, requested_active: active, identify_active: active, confirmed: true}),
    });
    if (initial.state !== "identify") {
      await c.sendLedAction("IDENTIFY");
      assert.equal(slot.state, "identify");
      // Reuse is a JSON copy, not a hidden reference to the original slot.
      state.snapshot = structuredClone(state.snapshotReuseCache["a::one"]);
    }
    active = false;
    await c.sendLedAction("CLEAR");
    assert.equal(state.snapshot.slots[0].state, initial.expected || initial.state);
    assert.equal(state.snapshotReuseCache["a::one"].slots[0].state, initial.expected || initial.state);
  });
}

test("locate completion keeps and patches the originating result after a scope change", async () => {
  const pending = deferred();
  const statuses = [];
  const originSlot = {slot:0, slot_label:"00", led_supported:true, identify_active:false};
  const state = {
    snapshotMode:false,
    snapshot:{selected_system_id:"a", selected_enclosure_id:"one", slots:[originSlot]},
    selectedSystemId:"a", selectedEnclosureId:"one", selectedSlot:0,
    latestRefreshToken:1, selectionEpoch:0, mappingDraftRevision:0,
    snapshotReuseCache:{}, mutationsInFlight:{}, mutationResults:{},
  };
  const context = {
    state, URLSearchParams,
    writeBlockedByPolicy:()=>false,
    getSlotById:()=>originSlot,
    setStatus(message, tone){ statuses.push([message, tone || "info"]); },
    sendScopedRequest:async()=>pending.promise,
    applySnapshot(){}, renderAll(){}, locateLightSourceLabel:()=>"synthetic enclosure",
    handleWriteRejection(){},
  };
  const c = load(["cloneJsonValue", "snapshotReuseCacheKey", ...guardNames, "sendLedAction"], context);
  const run = c.sendLedAction("IDENTIFY");
  await new Promise(resolve=>setImmediate(resolve));
  state.selectedSystemId = "b";
  state.selectedEnclosureId = "two";
  state.selectedSlot = 1;
  state.snapshot = {
    selected_system_id:"b", selected_enclosure_id:"two",
    slots:[{slot:1, slot_label:"01", identify_active:false}],
  };
  pending.resolve({
    ok:true, system_id:"a", enclosure_id:"one", slot:0, slot_label:"00",
    requested_active:true, identify_active:true, confirmed:true, readback_supported:true,
    paths:[{ses_device:"/dev/ses0", ses_element_id:7, identify_active:true}],
  });
  await run;

  assert.equal(state.snapshot.slots[0].identify_active, false, "the newly selected scope is untouched");
  assert.equal(state.snapshotReuseCache["a::one"].slots[0].identify_active, true);
  // Slot labels repeat across shelves, so a late result names where it came from.
  assert.match(statuses.at(-1)[0], /^a \/ one: Locate light on for slot 00/);
  assert.equal(state.mutationResults[JSON.stringify([JSON.stringify(["a", "one"]), "sendLedAction"])].succeeded, true);
});

for (const loaded of [true, false]) {
  test(`a saved assignment keeps its light warning on another shelf that is ${loaded ? "loaded" : "still loading"}`, async () => {
    const pending = deferred(), statuses = [], light = "Saved mapping. Bay 00: this light may still be on.";
    const shelf = (id, label) => ({selected_system_id: "a", selected_system_label: "System A", selected_enclosure_id: id, selected_enclosure_label: label, slots: []});
    const state = {
      snapshot: shelf("one", "Shelf One"), selectedSystemId: "a", selectedEnclosureId: "one", selectedSlot: 0,
      latestRefreshToken: 1, mappingDraftRevision: 0, snapshotReuseCache: {}, mappingFormScopeKey: "a|one||0", mappingFormBaseRevision: "r",
    };
    const c = load([...guardNames, "applyMappingChangeSnapshot", "mappingFormScopeKey", "saveMapping"], {
      state, mappingForm: {}, FormData: class { get() { return "draft"; } }, writeBlockedByPolicy: () => false,
      getSlotById: () => ({slot: 0, slot_label: "00", mapping_revision: "r"}), sendScopedRequest: () => pending.promise,
      setStatus(...args) { statuses.push(args); }, handleWriteRejection() {}, invalidateHistoryCaches() {}, invalidateSmartRequests() {},
      resetSasFabricData() {}, fetchStorageViewRuntime() {}, renderScopeAvailability() {}, renderAll() {},
    });
    const run = c.saveMapping({preventDefault() {}});
    await new Promise(resolve => setImmediate(resolve));
    state.selectedEnclosureId = "two";
    if (loaded) state.snapshot = shelf("two", "Shelf Two");
    pending.resolve({warning: light, snapshot: shelf("one", "Shelf One")});
    await run;
    const shown = `System A / Shelf One: ${light}`;
    // While the other shelf loads, the refresh that finishes shows the warning last.
    if (loaded) assert.deepEqual(statuses.at(-1), [shown, "warning"]);
    else assert.equal(state.mappingReadback.light, shown);
  });
}

for (const outcome of ["confirmed", "unconfirmed", "failed"]) {
  test(`a late ${outcome} locate result names its origin shelf after a scope change`, async () => {
    const pending = deferred();
    const statuses = [];
    const originSlot = {slot:0, slot_label:"00", led_supported:true, identify_active:false};
    const state = {
      snapshotMode:false,
      snapshot:{
        selected_system_id:"a", selected_system_label:"Synthetic System A",
        selected_enclosure_id:"one", selected_enclosure_label:"Shelf One", slots:[originSlot],
      },
      selectedSystemId:"a", selectedEnclosureId:"one", selectedSlot:0,
      latestRefreshToken:1, selectionEpoch:0, mappingDraftRevision:0,
      snapshotReuseCache:{}, mutationsInFlight:{}, mutationResults:{},
    };
    const context = {
      state, URLSearchParams,
      writeBlockedByPolicy:()=>false,
      getSlotById:()=>originSlot,
      setStatus(message, tone){ statuses.push([message, tone || "info"]); },
      sendScopedRequest:async()=>pending.promise,
      applySnapshot(){}, renderAll(){}, locateLightSourceLabel:()=>"synthetic enclosure",
      handleWriteRejection(){},
    };
    const c = load(["cloneJsonValue", "snapshotReuseCacheKey", ...guardNames, "sendLedAction"], context);
    const run = c.sendLedAction("IDENTIFY");
    await new Promise(resolve=>setImmediate(resolve));
    state.selectedEnclosureId = "two";
    state.snapshot = {selected_system_id:"a", selected_enclosure_id:"two", slots:[{slot:0, slot_label:"00"}]};
    if (outcome === "failed") pending.reject(new Error("synthetic failure"));
    else pending.resolve({
      ok:true, system_id:"a", enclosure_id:"one", slot:0, slot_label:"00", requested_active:true,
      identify_active:outcome === "confirmed" ? true : null, confirmed:outcome === "confirmed" ? true : null,
    });
    await run;

    const [message] = statuses.at(-1);
    assert.match(message, /^Synthetic System A \/ Shelf One: /);
    assert.match(message, /slot 00/);
    const retained = state.snapshotReuseCache["a::one"];
    if (outcome === "confirmed") assert.equal(retained.slots[0].state, "identify");
    else if (outcome === "unconfirmed") assert.equal(retained.slots[0].identify_active, false);
    else assert.equal(retained, undefined, "failed writes must not seed a locate cache");
  });
}

test("a late locate reply never puts an older shelf snapshot over a newer cached one", async () => {
  const pending = deferred();
  const originSlot = {slot:0, slot_label:"00", led_supported:true, identify_active:false, serial:"SANITIZED-OLD"};
  const state = {
    snapshotMode:false,
    snapshot:{selected_system_id:"a", selected_enclosure_id:"one", last_updated:"2026-01-01T00:00:00Z", slots:[originSlot]},
    selectedSystemId:"a", selectedEnclosureId:"one", selectedSlot:0,
    latestRefreshToken:1, selectionEpoch:0, mappingDraftRevision:0,
    snapshotReuseCache:{}, mutationsInFlight:{}, mutationResults:{},
  };
  const context = {
    state, URLSearchParams,
    writeBlockedByPolicy:()=>false,
    getSlotById:()=>originSlot,
    setStatus(){}, sendScopedRequest:async()=>pending.promise,
    applySnapshot(){}, renderAll(){}, locateLightSourceLabel:()=>"synthetic enclosure",
    handleWriteRejection(){},
  };
  const c = load(["cloneJsonValue", "snapshotReuseCacheKey", "snapshotUpdatedMs", ...guardNames, "sendLedAction"], context);
  const run = c.sendLedAction("IDENTIFY");
  await new Promise(resolve=>setImmediate(resolve));
  // The operator leaves, comes back long enough to load newer inventory for
  // this shelf, and leaves again before the slow reply arrives.
  state.snapshotReuseCache["a::one"] = {
    selected_system_id:"a", selected_enclosure_id:"one", last_updated:"2026-01-01T00:05:00Z",
    slots:[{slot:0, slot_label:"00", identify_active:false, serial:"SANITIZED-NEW"}],
  };
  state.selectedEnclosureId = "two";
  state.snapshot = {selected_system_id:"a", selected_enclosure_id:"two", slots:[]};
  pending.resolve({ok:true, slot:0, requested_active:true, identify_active:true, confirmed:true});
  await run;

  const kept = state.snapshotReuseCache["a::one"];
  assert.equal(kept.slots[0].serial, "SANITIZED-NEW");
  assert.equal(kept.slots[0].identify_active, true, "only the LED state is merged in");
  assert.equal(kept.last_updated, "2026-01-01T00:05:00Z");
});

test("a late locate reply also restores the system's automatic reuse entry", async () => {
  const pending = deferred();
  const originSlot = {slot:0, slot_label:"00", led_supported:true, identify_active:false};
  const origin = {selected_system_id:"a", selected_enclosure_id:"one", last_updated:"2026-01-01T00:00:00Z", slots:[originSlot]};
  const state = {
    snapshotMode:false, snapshot:origin,
    selectedSystemId:"a", selectedEnclosureId:"one", selectedSlot:0,
    latestRefreshToken:1, selectionEpoch:0, mappingDraftRevision:0,
    // What rememberReusableSnapshot() stores for the shelf the operator is on.
    snapshotReuseCache:{"a::one":structuredClone(origin), "a::__auto__":structuredClone(origin)},
    mutationsInFlight:{}, mutationResults:{},
  };
  const context = {
    state, URLSearchParams,
    writeBlockedByPolicy:()=>false,
    getSlotById:()=>originSlot,
    setStatus(){}, sendScopedRequest:async()=>pending.promise,
    applySnapshot(){}, renderAll(){}, locateLightSourceLabel:()=>"synthetic enclosure",
    handleWriteRejection(){},
  };
  const c = load(["cloneJsonValue", "snapshotReuseCacheKey", "snapshotUpdatedMs", ...guardNames, "sendLedAction"], context);
  const run = c.sendLedAction("IDENTIFY");
  await new Promise(resolve=>setImmediate(resolve));
  state.selectedSystemId = "b";
  state.selectedEnclosureId = "two";
  state.snapshot = {selected_system_id:"b", selected_enclosure_id:"two", slots:[]};
  pending.resolve({ok:true, slot:0, requested_active:true, identify_active:true, confirmed:true});
  await run;

  // Switching back through the system selector looks up the automatic key.
  const auto = state.snapshotReuseCache["a::__auto__"];
  assert.ok(auto, "the automatic entry for the origin system was dropped");
  assert.equal(auto.selected_enclosure_id, "one");
  assert.equal(auto.slots[0].identify_active, true);
  assert.equal(state.snapshotReuseCache["a::one"].slots[0].identify_active, true);
});

test("a late locate reply leaves another shelf's automatic entry alone", async () => {
  const pending = deferred();
  const originSlot = {slot:0, slot_label:"00", led_supported:true, identify_active:false};
  const origin = {selected_system_id:"a", selected_enclosure_id:"one", last_updated:"2026-01-01T00:00:00Z", slots:[originSlot]};
  const other = {selected_system_id:"a", selected_enclosure_id:"three", last_updated:"2026-01-01T00:05:00Z", slots:[]};
  const state = {
    snapshotMode:false, snapshot:origin,
    selectedSystemId:"a", selectedEnclosureId:"one", selectedSlot:0,
    latestRefreshToken:1, selectionEpoch:0, mappingDraftRevision:0,
    snapshotReuseCache:{"a::one":structuredClone(origin)}, mutationsInFlight:{}, mutationResults:{},
  };
  const context = {
    state, URLSearchParams,
    writeBlockedByPolicy:()=>false,
    getSlotById:()=>originSlot,
    setStatus(){}, sendScopedRequest:async()=>pending.promise,
    applySnapshot(){}, renderAll(){}, locateLightSourceLabel:()=>"synthetic enclosure",
    handleWriteRejection(){},
  };
  const c = load(["cloneJsonValue", "snapshotReuseCacheKey", "snapshotUpdatedMs", ...guardNames, "sendLedAction"], context);
  const run = c.sendLedAction("IDENTIFY");
  await new Promise(resolve=>setImmediate(resolve));
  // The operator moved to another shelf of the same system, then away.
  state.snapshotReuseCache["a::three"] = structuredClone(other);
  state.snapshotReuseCache["a::__auto__"] = structuredClone(other);
  state.selectedSystemId = "b";
  state.snapshot = {selected_system_id:"b", selected_enclosure_id:"two", slots:[]};
  pending.resolve({ok:true, slot:0, requested_active:true, identify_active:true, confirmed:true});
  await run;

  // The automatic entry for the other shelf survives unchanged, so the
  // system selector can still reopen it.
  assert.deepEqual(state.snapshotReuseCache["a::__auto__"], other);
});

test("a late locate reply drops an automatic combined view that includes the shelf", async () => {
  const pending = deferred();
  const originSlot = {slot:0, slot_label:"00", led_supported:true, identify_active:false};
  const origin = {selected_system_id:"a", selected_enclosure_id:"one", last_updated:"2026-01-01T00:00:00Z", slots:[originSlot]};
  const combined = {selected_system_id:"a", selected_enclosure_id:"one+two", last_updated:"2026-01-01T00:05:00Z", slots:[]};
  const state = {
    snapshotMode:false, snapshot:origin,
    selectedSystemId:"a", selectedEnclosureId:"one", selectedSlot:0,
    latestRefreshToken:1, selectionEpoch:0, mappingDraftRevision:0,
    snapshotReuseCache:{"a::one":structuredClone(origin)}, mutationsInFlight:{}, mutationResults:{},
  };
  const context = {
    state, URLSearchParams,
    writeBlockedByPolicy:()=>false,
    getSlotById:()=>originSlot,
    setStatus(){}, sendScopedRequest:async()=>pending.promise,
    applySnapshot(){}, renderAll(){}, locateLightSourceLabel:()=>"synthetic enclosure",
    handleWriteRejection(){},
  };
  const c = load(["cloneJsonValue", "snapshotReuseCacheKey", "snapshotUpdatedMs", ...guardNames, "sendLedAction"], context);
  const run = c.sendLedAction("IDENTIFY");
  await new Promise(resolve=>setImmediate(resolve));
  state.snapshotReuseCache["a::__auto__"] = structuredClone(combined);
  state.selectedSystemId = "b";
  state.snapshot = {selected_system_id:"b", selected_enclosure_id:"two", slots:[]};
  pending.resolve({ok:true, slot:0, requested_active:true, identify_active:true, confirmed:true});
  await run;

  assert.equal(state.snapshotReuseCache["a::__auto__"], undefined);
  assert.equal(state.snapshotReuseCache["a::one"].slots[0].identify_active, true);
});

test("a locate result in the same scope keeps its plain message", async () => {
  const statuses = [];
  const originSlot = {slot:0, slot_label:"00", led_supported:true, identify_active:false};
  const state = {
    snapshotMode:false,
    snapshot:{selected_system_id:"a", selected_system_label:"Synthetic System A", selected_enclosure_id:"one", slots:[originSlot]},
    selectedSystemId:"a", selectedEnclosureId:"one", selectedSlot:0,
    latestRefreshToken:1, selectionEpoch:0, mappingDraftRevision:0,
    snapshotReuseCache:{}, mutationsInFlight:{}, mutationResults:{},
  };
  const context = {
    state, URLSearchParams,
    writeBlockedByPolicy:()=>false,
    getSlotById:()=>originSlot,
    setStatus(message, tone){ statuses.push([message, tone || "info"]); },
    sendScopedRequest:async()=>({ok:true, slot:0, requested_active:true, identify_active:true, confirmed:true}),
    applySnapshot(){}, renderAll(){}, locateLightSourceLabel:()=>"synthetic enclosure",
    handleWriteRejection(){},
  };
  const c = load(["cloneJsonValue", "snapshotReuseCacheKey", ...guardNames, "sendLedAction"], context);
  await c.sendLedAction("IDENTIFY");
  assert.equal(statuses.at(-1)[0], "Locate light on for slot 00, confirmed through synthetic enclosure.");
});

for (const action of ["IDENTIFY", "CLEAR"]) {
  for (const changeScope of [false, true]) {
    test(`partial ${action} locate warns without claiming every path (${changeScope ? "late" : "current"})`, async () => {
      const pending = deferred();
      const statuses = [];
      const requested = action === "IDENTIFY";
      const originSlot = {slot:0, slot_label:"00", led_supported:true, identify_active:!requested};
      const state = {
        snapshotMode:false,
        snapshot:{selected_system_id:"a", selected_enclosure_id:"one", slots:[originSlot]},
        selectedSystemId:"a", selectedEnclosureId:"one", selectedSlot:0,
        latestRefreshToken:1, selectionEpoch:0, mappingDraftRevision:0,
        snapshotReuseCache:{}, mutationsInFlight:{}, mutationResults:{},
      };
      const context = {
        state, URLSearchParams, writeBlockedByPolicy:()=>false, getSlotById:()=>originSlot,
        setStatus(message, tone){ statuses.push([message, tone || "info"]); },
        sendScopedRequest:async()=>pending.promise,
        applySnapshot(){}, renderAll(){}, locateLightSourceLabel:()=>"synthetic enclosure", handleWriteRejection(){},
      };
      const c = load(["cloneJsonValue", "snapshotReuseCacheKey", ...guardNames, "sendLedAction"], context);
      const run = c.sendLedAction(action);
      await new Promise(resolve=>setImmediate(resolve));
      if (changeScope) {
        state.selectedSystemId = "b";
        state.selectedEnclosureId = "two";
        state.selectionEpoch++;
        state.snapshot = {selected_system_id:"b", selected_enclosure_id:"two", slots:[{slot:0, identify_active:false}]};
      }
      pending.resolve({
        ok:true, system_id:"a", enclosure_id:"one", slot:0, requested_active:requested,
        identify_active:requested ? true : null, confirmed:false, partial:true,
        failures:["synthetic failure ".repeat(1000)],
      });
      await run;
      const [message, tone] = statuses.at(-1);
      assert.equal(tone, "warning");
      assert.match(message, /another path failed/);
      assert.match(message, /Not all paths are confirmed/);
      assert.doesNotMatch(message, /synthetic failure|confirmed through synthetic enclosure/);
      assert.ok(message.length < 250);
      if (changeScope) {
        assert.match(message, /^a \/ one: /);
        assert.equal(state.snapshot.slots[0].identify_active, false, "another shelf must not be patched");
      } else {
        assert.equal(state.snapshot.slots[0].identify_active, true, "an unknown clear must not patch off");
      }
    });
  }
}

test("locate completion patches the newest snapshot after a same-scope refresh", async () => {
  const pending = deferred();
  const originSlot = {slot:0, slot_label:"00", led_supported:true, identify_active:false};
  const state = {
    snapshotMode:false,
    snapshot:{selected_system_id:"a", selected_enclosure_id:"one", slots:[originSlot]},
    selectedSystemId:"a", selectedEnclosureId:"one", selectedSlot:0,
    latestRefreshToken:1, selectionEpoch:0, mappingDraftRevision:0,
    snapshotReuseCache:{}, mutationsInFlight:{}, mutationResults:{},
  };
  const context = {
    state, URLSearchParams,
    writeBlockedByPolicy:()=>false,
    getSlotById:()=>originSlot,
    setStatus(){}, sendScopedRequest:async()=>pending.promise,
    applySnapshot(){}, renderAll(){}, locateLightSourceLabel:()=>"synthetic enclosure",
    handleWriteRejection(){},
  };
  const c = load(["cloneJsonValue", "snapshotReuseCacheKey", ...guardNames, "sendLedAction"], context);
  const run = c.sendLedAction("IDENTIFY");
  await new Promise(resolve=>setImmediate(resolve));
  state.latestRefreshToken++;
  const refreshedSnapshot = {
    selected_system_id:"a", selected_enclosure_id:"one", refreshed_marker:true,
    slots:[{slot:0, slot_label:"00", identify_active:false}],
  };
  state.snapshot = refreshedSnapshot;
  pending.resolve({
    ok:true, system_id:"a", enclosure_id:"one", slot:0, slot_label:"00",
    requested_active:true, identify_active:true, confirmed:true, readback_supported:true, paths:[],
  });
  await run;

  assert.equal(state.snapshot, refreshedSnapshot, "the completed refresh remains authoritative");
  assert.equal(state.snapshot.slots[0].identify_active, true);
  assert.equal(state.snapshotReuseCache["a::one"].refreshed_marker, true);
  assert.equal(state.snapshotReuseCache["a::one"].slots[0].identify_active, true);
});

test("locate mismatch patches the readback state and shows a plain warning", async () => {
  const statuses = [];
  const slot = {slot:0, slot_label:"00", led_supported:true, identify_active:true};
  const state = {
    snapshotMode:false,
    snapshot:{selected_system_id:"a", selected_enclosure_id:"one", slots:[slot]},
    selectedSystemId:"a", selectedEnclosureId:"one", selectedSlot:0,
    latestRefreshToken:1, selectionEpoch:0, mappingDraftRevision:0,
    snapshotReuseCache:{}, mutationsInFlight:{}, mutationResults:{},
  };
  const context = {
    state, URLSearchParams,
    writeBlockedByPolicy:()=>false,
    getSlotById:()=>slot,
    setStatus(message, tone){ statuses.push([message, tone || "info"]); },
    sendScopedRequest:async()=>({
      ok:true, system_id:"a", enclosure_id:"one", slot:0, slot_label:"00",
      requested_active:true, identify_active:false, confirmed:false, readback_supported:true,
      paths:[{ses_device:"/dev/ses0", ses_element_id:7, identify_active:false}],
    }),
    applySnapshot(){}, renderAll(){}, locateLightSourceLabel:()=>"synthetic enclosure",
    handleWriteRejection(){},
  };
  const c = load(["cloneJsonValue", "snapshotReuseCacheKey", ...guardNames, "sendLedAction"], context);
  await c.sendLedAction("IDENTIFY");

  assert.equal(state.snapshot.slots[0].identify_active, false);
  assert.deepEqual(statuses.at(-1), [
    "The enclosure did not confirm the locate light is on for slot 00.",
    "warning",
  ]);
});

for (const outcome of ["success", "failure"]) {
  test(`auto-refresh timer waits for an in-flight locate write (${outcome})`, async () => {
    const pending = deferred();
    const state = { snapshotMode:false, autoRefresh:true, refreshIntervalSeconds:30, refreshesInFlight:0, snapshot:{selected_system_id:"a",selected_enclosure_id:"one"}, selectedSystemId:"a", selectedEnclosureId:"one", selectedSlot:0, latestRefreshToken:1, mappingDraftRevision:0, snapshotReuseCache:{} };
    const statuses = []; const timers = []; let rejections = 0, refreshes = 0;
    const context = {state, URLSearchParams, Date, Number, Math, window:{setTimeout(cb){ timers.push(cb); return timers.length; }},
      cancelAutoRefreshTimer(){}, autoRefreshPauseReason:()=>null, renderTimingSurfaces(){}, ensureTimingTick(){},
      async refreshSnapshot(){ refreshes++; state.latestRefreshToken++; },
      writeBlockedByPolicy:()=>false,
      getSlotById:()=>({slot:0,slot_label:"00",led_supported:true}),
      setStatus(m, tone){ statuses.push([m, tone||"info"]); },
      sendScopedRequest:async ()=>pending.promise,
      applySnapshot(){}, renderAll(){}, scheduleSmartPrefetch(){}, locateLightSourceLabel:()=>"synthetic",
      handleWriteRejection(){ rejections++; } };
    const c = load(["cloneJsonValue", "snapshotReuseCacheKey", ...guardNames, "sendLedAction", "scheduleAutoRefresh"], context);
    c.scheduleAutoRefresh();
    const run = c.sendLedAction("IDENTIFY");
    await new Promise(r => setImmediate(r));
    await timers.shift()();
    assert.equal(refreshes, 0, "the timer must not start a refresh while a write is in flight");
    assert.equal(timers.length, 1, "the timer reschedules itself instead");
    if (outcome === "success") pending.resolve({
      ok:true, system_id:"a", enclosure_id:"one", slot:0, slot_label:"00",
      requested_active:true, identify_active:true, confirmed:true, readback_supported:true, paths:[],
    });
    else { const err = new Error("Request failed with 403"); err.status = 403; pending.reject(err); }
    await run;
    const [message, tone] = statuses[statuses.length - 1];
    if (outcome === "success") { assert.match(message, /Locate light on for slot 00/); assert.equal(rejections, 0); }
    else { assert.match(message, /Could not change the locate light/); assert.equal(tone, "error"); assert.equal(rejections, 1); }
    await timers.shift()();
    assert.equal(refreshes, 1, "the next tick refreshes once the write has finished");
  });
}

test("a write started before a manual refresh does not hold the next auto-refresh tick", async () => {
  const pending = deferred();
  const state = { snapshotMode:false, autoRefresh:true, refreshIntervalSeconds:30, refreshesInFlight:0, snapshot:{selected_system_id:"a",selected_enclosure_id:"one"}, selectedSystemId:"a", selectedEnclosureId:"one", selectedSlot:0, latestRefreshToken:1, mappingDraftRevision:0, snapshotReuseCache:{} };
  const timers = []; let refreshes = 0;
  const context = {state, URLSearchParams, Date, Number, Math, window:{setTimeout(cb){ timers.push(cb); return timers.length; }},
    cancelAutoRefreshTimer(){}, autoRefreshPauseReason:()=>null, renderTimingSurfaces(){}, ensureTimingTick(){},
    async refreshSnapshot(){ refreshes++; state.latestRefreshToken++; },
    writeBlockedByPolicy:()=>false,
    getSlotById:()=>({slot:0,slot_label:"00",led_supported:true}),
    setStatus(){}, sendScopedRequest:async ()=>pending.promise,
    applySnapshot(){}, renderAll(){}, scheduleSmartPrefetch(){}, locateLightSourceLabel:()=>"synthetic",
    handleWriteRejection(){} };
  const c = load(["cloneJsonValue", "snapshotReuseCacheKey", ...guardNames, "sendLedAction", "scheduleAutoRefresh"], context);
  c.scheduleAutoRefresh();
  const run = c.sendLedAction("IDENTIFY");
  await new Promise(r => setImmediate(r));
  state.latestRefreshToken++; // a manual refresh moved the epoch; the write is now stale
  await timers.shift()();
  assert.equal(refreshes, 1, "a stale write must not postpone auto-refresh for the new epoch");
  pending.resolve({
    ok:true, system_id:"a", enclosure_id:"one", slot:0, slot_label:"00",
    requested_active:true, identify_active:true, confirmed:true, readback_supported:true, paths:[],
  });
  await run;
});

for (const outcome of ["success", "failure"]) {
 test(`storage runtime ignores old-scope ${outcome}`, async () => {
  const d=deferred(); let applied=0, statuses=0, renders=0;
  const state={snapshotMode:false, selectedSystemId:"a",selectedEnclosureId:"one",storageViewsRuntimeRequestToken:0};
  const names=["currentUiScopeKey", "fetchStorageViewRuntime"].filter(n=>source.includes(`function ${n}(`));
  const c=load(names,{state,renderSelectors(){renders++;},buildSelectionParams:()=>new URLSearchParams(),retryBusyRead:(read)=>read(),fetchJson:()=>d.promise,applyStorageViewRuntime(){applied++;},renderAll(){renders++;},renderStorageViewRuntimeStatus(){},setStatus(){statuses++;}});
  const p=c.fetchStorageViewRuntime(false,true); state.selectedSystemId="b"; state.storageViewsRuntimeLoading=true;
  const before=renders;
  if(outcome==="success") d.resolve({system_id:"a",views:[]}); else d.reject(new Error("synthetic failure"));
  await p;
  assert.equal(applied,0); assert.equal(statuses,0); assert.equal(renders,before); assert.equal(state.storageViewsRuntimeLoading,true);
 });
}
test("quiet runtime failure is explicitly stale and retryable", async () => {
 const state={snapshotMode:false,selectedSystemId:"a",selectedEnclosureId:"one",storageViewsRuntimeRequestToken:0,storageViewsRuntime:{system_id:"a",views:[{id:"old"}]}}; let status="";
 const names=["currentUiScopeKey", "fetchStorageViewRuntime"].filter(n=>source.includes(`function ${n}(`));
 const c=load(names,{state,renderSelectors(){},renderAll(){},renderStorageViewRuntimeStatus(){},buildSelectionParams:()=>new URLSearchParams(),retryBusyRead:(read)=>read(),fetchJson:async()=>{throw new Error("synthetic unavailable");},setStatus(m){status=m;}});
 await c.fetchStorageViewRuntime(false,true);
 assert.match(status,/Storage view refresh failed/);
 assert.equal(state.storageViewsRuntimeError,"synthetic unavailable");
});

for (const included of [true, false]) {
 test(`export explanation uses selected view identity, included=${included}`, () => {
  const state={selectedSlot:7,selectedStorageViewRuntimeId:"virtual",snapshot:{selected_enclosure_id:"one"},history:{panelOpen:false},export:{packaging:"auto",estimate:{},includeStorageViews:included}};
  const note={textContent:""};
  const names=["snapshotExportSelectionDescription", "syncSnapshotExportDialog"].filter(n=>source.includes(`function ${n}(`));
  const c=load(names,{state,exportRedactToggle:null,exportPackagingSelect:null,exportAllowOversizeToggle:null,exportSnapshotNote:note,exportSnapshotWindowHint:null,exportSnapshotConfirm:null,exportEstimateRetry:null,renderSnapshotExportScopeControls(){},getSelectedEnclosureOption:()=>({label:"Live Shelf"}),selectedExportEnclosureIds:()=>["one"],selectedExportStorageViewIds:()=>included?["virtual"]:[],snapshotExportRequestPayload:()=>({selected_slot:7,selected_storage_view_id:"virtual",storage_view_ids:included?["virtual"]:[]}),getStorageViewRuntimeById:()=>({label:"Virtual Archive",slots:[{slot_index:7,slot_label:"07"}]}),getSlotById:()=>({slot_label:"WRONG LIVE BAY"}),formatHistoryWindowDescription:()=>"24h",currentHistoryWindowHours:()=>24,isHistoryAvailable:()=>false,renderSnapshotExportEstimate(){}});
  c.syncSnapshotExportDialog();
  assert.match(note.textContent,/Virtual Archive/);
  assert.doesNotMatch(note.textContent,/WRONG LIVE BAY|No slot is currently selected/);
  assert.match(note.textContent,included?/stay selected/:/not included|cleared/);
 });
}

test("history and export declare honest accessible state", () => {
 const template=fs.readFileSync(path.join(root,"app/templates/index.html"),"utf8");
 assert.match(template, /id="export-snapshot-dialog"[^>]*aria-labelledby="export-snapshot-title"/);
 assert.match(template, /id="history-toggle-button"[^>]*aria-controls="detail-history-panel"/);
 assert.doesNotMatch(source,/History backend reachable, but this slot query failed/);
 assert.match(helpers.functionSource(source,"renderHistoryPanel"),/aria-pressed/);
});

function importFixture() {
  const state = {snapshotMode:false, snapshot:{selected_system_id:"a",selected_enclosure_id:"one"}, selectedSystemId:"a",selectedEnclosureId:"one",selectedSlot:0,latestRefreshToken:1,mappingDraftRevision:0};
  const input = {value:"",files:[]};
  const requests = [], applied = [], errors = [];
  const c = load([...guardNames, "applyMappingChangeSnapshot", "importMappingsFromFile"], {
    state, mappingImportFile:input, importMappingsButton:null, confirmActionDialog:async()=>true,
    mappingImportUnavailableReason:()=>"", mappingImportPreviewMessage:()=>"confirm",
    writeBlockedByPolicy:()=>false, setStatus(){},
    sendScopedRequest:async url => { requests.push(url); return url.endsWith("preview") ? {revision:"r"} : {snapshot:{},imported:1}; },
    applySnapshot:s=>applied.push(s), invalidateHistoryCaches(){}, resetSasFabricData(){}, fetchStorageViewRuntime(){}, fetchSasFabric(){}, renderAll(){}, scheduleSmartPrefetch(){},
    handleWriteRejection:e=>errors.push(e),
  });
  function select(file) { input.files=[file]; input.value=file.name; }
  return {c,state,input,requests,applied,errors,select};
}
function abandonImport(state, transition) {
  if (transition === "system") state.selectedSystemId="b";
  if (transition === "enclosure") state.selectedEnclosureId="two";
  if (transition === "slot") state.selectedSlot=1;
  if (transition === "refresh") state.latestRefreshToken++;
  if (transition === "draft") state.mappingDraftRevision++;
}
const tick = () => new Promise(resolve=>setImmediate(resolve));
for (const phase of ["read", "preview"]) {
  for (const transition of ["system","enclosure","slot","refresh","draft"]) {
    for (const newerName of [null,"newer.json","synthetic.json"]) {
      test(`import ownership ${phase}/${transition}/newer=${newerName}`, async () => {
        const h=importFixture(), pending=deferred();
        const file={name:"synthetic.json",text:()=>phase==="read"?pending.promise:Promise.resolve("{}")};
        h.select(file);
        h.c.sendScopedRequest=async url=>{h.requests.push(url); return pending.promise;};
        const run=h.c.importMappingsFromFile(file);
        await tick();
        assert.equal(h.requests.length,phase==="read"?0:1);
        abandonImport(h.state,transition);
        const newer={name:newerName,text:async()=>"{}"};
        if(newerName) h.select(newer);
        pending.resolve(phase==="read"?"{}":{revision:"r"});
        await run;
        assert.equal(h.input.value,newerName || "");
        if(newerName) assert.equal(h.input.files[0],newer);
        assert.equal(h.requests.length,phase==="read"?0:1);
        assert.equal(h.applied.length,0);
        assert.equal(h.errors.length,0);
      });
    }
  }
}
for (const phase of ["read","preview"]) {
  test(`import ownership stale ${phase} error clears own file silently`, async()=>{
    const h=importFixture(), pending=deferred();
    const file={name:"synthetic.json",text:()=>phase==="read"?pending.promise:Promise.resolve("{}")};
    h.select(file);
    h.c.sendScopedRequest=async url=>{h.requests.push(url);return pending.promise;};
    const run=h.c.importMappingsFromFile(file); await tick();
    abandonImport(h.state,"draft"); pending.reject(new Error("synthetic failure")); await run;
    assert.equal(h.input.value,""); assert.equal(h.errors.length,0); assert.equal(h.applied.length,0);
  });
}
for (const outcome of ["success","cancel","read-error","preview-error","import-error"]) {
  test(`import ownership ${outcome} cleanup`,async()=>{
    const h=importFixture();
    const file={name:"synthetic.json",text:async()=>{if(outcome==="read-error") throw new Error("read");return "{}";}};
    h.select(file); h.c.confirmActionDialog=async()=>outcome!=="cancel";
    h.c.sendScopedRequest=async url=>{h.requests.push(url);if(url.endsWith(outcome==="preview-error"?"preview":"import") && outcome.endsWith("error")) throw new Error("request");return {revision:"r",snapshot:{},imported:1};};
    await h.c.importMappingsFromFile(file);
    assert.equal(h.input.value,""); assert.equal(h.applied.length,outcome==="success"?1:0);
    assert.equal(h.errors.length,outcome.endsWith("error")?1:0);
  });
}
for (const sameObject of [false,true]) {
  for (const reverse of [false,true]) {
    test(`import ownership overlapping operations sameObject=${sameObject} reverse=${reverse}`,async()=>{
      const h=importFixture(), first=deferred(), second=deferred(); let reads=0;
      const a={name:"synthetic.json",text:()=>reads++===0?first.promise:second.promise};
      const b=sameObject?a:{name:"synthetic.json",text:()=>second.promise};
      h.select(a);const old=h.c.importMappingsFromFile(a);await tick();
      h.state.selectedEnclosureId="two"; h.state.snapshot.selected_enclosure_id="two";
      h.select(b);const newer=h.c.importMappingsFromFile(b);await tick();
      if(reverse) {
        second.resolve("{}"); await newer; assert.equal(h.input.value,"");
        const third={name:"synthetic.json",text:async()=>"{}"}; h.select(third);
        first.resolve("{}");await old;assert.equal(h.input.value,"synthetic.json");assert.equal(h.input.files[0],third);
      } else {
        first.resolve("{}");await old;assert.equal(h.input.value,"synthetic.json");assert.equal(h.input.files[0],b);
        second.resolve("{}");await newer;assert.equal(h.input.value,"");
      }
      assert.equal(h.requests.length,2);assert.equal(h.applied.length,1);
    });
  }
}

test("runtime removal of selected view rerenders the now-live grid", async () => {
 const state={snapshotMode:false,selectedSystemId:"a",selectedEnclosureId:"one",selectedStorageViewRuntimeId:"removed",storageViewsRuntimeRequestToken:0};let rendered=0;
 const c=load(["currentUiScopeKey","fetchStorageViewRuntime"],{state,renderSelectors(){},renderAll(){rendered++;},renderStorageViewRuntimeStatus(){},buildSelectionParams:()=>new URLSearchParams(),retryBusyRead:(read)=>read(),fetchJson:async()=>({system_id:"a",views:[]}),applyStorageViewRuntime(){state.selectedStorageViewRuntimeId="";},setStatus(){}});
 await c.fetchStorageViewRuntime(false,true);
 assert.equal(rendered,1);
});

// #837: a storage-view candidate's bay number only names a disk inside its own
// enclosure. Front and rear enclosures both have a bay 3 holding different disks.
const BAY_SCOPE_FUNCTIONS = ["storageViewSlotBayInEnclosure", "isLiveStyledStorageView", "storageViewSlotIsManualOnly", "getLiveBackedStorageViewSlot", "buildStorageViewHistoryContextSlot"];
function bayScopeFixture({ liveEnclosureId, selectedEnclosureId = liveEnclosureId }) {
  const bays = {
    front: { slot: 3, enclosure_id: "front", serial: "SANITIZED-FRONT-3" },
    rear: { slot: 3, enclosure_id: "rear", serial: "SANITIZED-REAR-3" },
    unscoped: { slot: 3, enclosure_id: null, serial: "SANITIZED-UNSCOPED-3" },
  };
  const state = { selectedEnclosureId, snapshot: { selected_enclosure_id: liveEnclosureId } };
  return load(BAY_SCOPE_FUNCTIONS.filter(n => source.includes(`function ${n}(`)), {
    state,
    Number,
    Boolean,
    getSlotById: (slotNumber) => (slotNumber === 3 ? bays[state.snapshot.selected_enclosure_id ?? "unscoped"] || null : null),
    currentLiveEnclosureId: () => state.selectedEnclosureId || state.snapshot.selected_enclosure_id || null,
  });
}
const rearCandidate = { slot_index: 0, slot_label: "R0", snapshot_slot: 3, snapshot_enclosure_id: "rear", serial: "SANITIZED-REAR-3" };
const frontCandidate = { slot_index: 1, slot_label: "R1", snapshot_slot: 3, snapshot_enclosure_id: "front", serial: "SANITIZED-FRONT-3" };

test("HA saved chassis history requests use the backing enclosure", () => {
  const c = load(["storageViewHistoryParams"], {
    URLSearchParams,
    buildSelectionParams: () => new URLSearchParams("system_id=ha&enclosure_id=node-a"),
  });
  const params = c.storageViewHistoryParams({
    source: "selected_enclosure_snapshot",
    backing_enclosure_id: "node-b",
  });
  assert.equal(params.get("system_id"), "ha");
  assert.equal(params.get("enclosure_id"), "node-b");
});
for (const [name, liveEnclosureId, slot, expectedSerial] of [
  ["foreign rear bay on the front shelf", "front", rearCandidate, null],
  ["own front bay on the front shelf", "front", frontCandidate, "SANITIZED-FRONT-3"],
  ["foreign front bay on the rear shelf", "rear", frontCandidate, null],
  ["own rear bay on the rear shelf", "rear", rearCandidate, "SANITIZED-REAR-3"],
  ["bay without recorded enclosure", "front", { slot_index: 2, snapshot_slot: 3 }, null],
  ["bay with null recorded enclosure", "front", { slot_index: 2, snapshot_slot: 3, snapshot_enclosure_id: null }, null],
  ["recorded enclosure with no rendered enclosure", undefined, frontCandidate, null],
]) {
  test(`live-backed storage view slot stays in its own enclosure: ${name}`, () => {
    const c = bayScopeFixture({ liveEnclosureId });
    const view = { id: "chassis", kind: "ses_enclosure", backing_enclosure_id: liveEnclosureId || null };
    const liveSlot = c.getLiveBackedStorageViewSlot(view, slot);
    assert.equal(liveSlot?.serial ?? null, expectedSerial);
  });
}

test("mismatched saved chassis cannot send LED or mapping writes to the page enclosure", async () => {
  const storageView = {
    id: "primary-chassis",
    kind: "ses_enclosure",
    backing_enclosure_id: "node-a",
  };
  const storageViewSlot = {
    slot_index: 0,
    slot_label: "00",
    snapshot_slot: 3,
    snapshot_enclosure_id: "node-a",
  };
  const state = {
    snapshotMode: false,
    snapshot: { selected_system_id: "synthetic-system", selected_enclosure_id: "node-b" },
    selectedSystemId: "synthetic-system",
    selectedEnclosureId: "node-b",
    selectedStorageViewRuntimeId: "primary-chassis",
    selectedSlot: 0,
    latestRefreshToken: 1,
    mappingDraftRevision: 0,
  };
  const requests = [];
  const statuses = [];
  const context = {
    state,
    Number,
    Boolean,
    URLSearchParams,
    mappingForm: {},
    FormData: class { get() { return "draft"; } },
    writeBlockedByPolicy: () => false,
    getSelectedStorageViewRuntime: () => storageView,
    getSelectedStorageViewRuntimeSlot: () => storageViewSlot,
    getSlotById: () => ({
      slot: 3,
      slot_label: "03",
      enclosure_id: "node-b",
      led_supported: true,
      mapping_supported: true,
      mapping_revision: "revision-b",
    }),
    setStatus: (message, tone) => statuses.push({ message, tone }),
    sendScopedRequest: async (url) => {
      requests.push(url);
      return { snapshot: state.snapshot };
    },
    captureMutationContext: () => ({ operation: "synthetic" }),
    mutationContextIsCurrent: () => true,
    finishMutationContext: () => {},
    applySnapshot: () => {},
    invalidateHistoryCaches: () => {},
    renderAll: () => {},
    scheduleSmartPrefetch: () => {},
    locateLightSourceLabel: () => "synthetic",
    handleWriteRejection: () => {},
  };
  const optionalFunctions = ["reportStorageViewActionMismatch"]
    .filter((name) => source.includes(`function ${name}(`));
  const c = load([
    "storageViewSlotBayInEnclosure",
    "isLiveStyledStorageView",
    "storageViewSlotIsManualOnly",
    "getLiveBackedStorageViewSlot",
    ...optionalFunctions,
    "mappingFormScopeKey",
    "getSelectedLiveSlot",
    "sendLedAction",
    "saveMapping",
  ], context);

  assert.equal(c.getLiveBackedStorageViewSlot(storageView, storageViewSlot), null);
  await c.sendLedAction("IDENTIFY");
  await c.saveMapping({ preventDefault() {} });

  assert.deepEqual(requests, []);
  assert.equal(statuses.length, 2);
  assert.match(statuses[0].message, /different enclosure/i);
  assert.match(statuses[1].message, /different enclosure/i);
});
for (const [name, backing, slot, expected] of [
  ["foreign rear bay on a front-backed view", "front", rearCandidate, { slot: 0, enclosure_id: "storage-view:boot", history_source_label: null }],
  ["own front bay on a front-backed view", "front", frontCandidate, { slot: 3, enclosure_id: "front", history_source_label: "Backing Shelf" }],
  ["own rear bay on a rear-backed view", "rear", rearCandidate, { slot: 3, enclosure_id: "rear", history_source_label: "Backing Shelf" }],
  ["foreign front bay on a rear-backed view", "rear", frontCandidate, { slot: 1, enclosure_id: "storage-view:boot", history_source_label: null }],
  ["bay without recorded enclosure", "front", { slot_index: 2, snapshot_slot: 3 }, { slot: 2, enclosure_id: "storage-view:boot", history_source_label: null }],
  ["recorded enclosure with no backing or live enclosure", null, frontCandidate, { slot: 1, enclosure_id: "storage-view:boot", history_source_label: null }],
]) {
  test(`storage view history target stays in its own enclosure: ${name}`, () => {
    const c = bayScopeFixture({ liveEnclosureId: backing || undefined, selectedEnclosureId: backing || null });
    const view = { id: "boot", label: "Boot", kind: "boot_devices", backing_enclosure_id: backing, backing_enclosure_label: "Backing Shelf" };
    const target = c.buildStorageViewHistoryContextSlot(view, slot);
    assert.deepEqual(
      { slot: target.slot, enclosure_id: target.enclosure_id, history_source_label: target.history_source_label },
      expected,
    );
    assert.equal(target.enclosure_label, expected.enclosure_id.startsWith("storage-view:") ? "Boot" : "Backing Shelf");
  });
}

function lightNoticeFixture() {
  const status = [], detailLightNotice = {textContent: "", dataset: {}}, scrolls = [], sent = [], refreshes = [];
  const slot = {slot: 0, slot_label: "00", led_supported: true, state: "healthy", present: true};
  const state = {snapshotMode: false, snapshot: {selected_system_id: "a", selected_enclosure_id: "one", slots: [slot]},
    selectedSystemId: "a", selectedEnclosureId: "one", selectedSlot: 0, latestRefreshToken: 1, selectionEpoch: 0,
    mappingDraftRevision: 0, snapshotReuseCache: {}, mutationsInFlight: {}, mutationResults: {}};
  let reply;
  const c = load(["cloneJsonValue", "snapshotReuseCacheKey", "snapshotUpdatedMs", ...guardNames, "applyMappingChangeSnapshot", "showLightNotice", "sendLedAction"], {
    state, detailLightNotice, URLSearchParams, writeBlockedByPolicy: () => false, getSlotById: () => slot, renderAll() {}, handleWriteRejection() {},
    refreshSnapshot: (...args) => { refreshes.push(args); },
    detailLedControls: {getBoundingClientRect: () => ({top: 100})},
    window: {innerHeight: 800, scrollBy: () => scrolls.push("page")},
    setTextIfChanged: (node, text) => { node.textContent = text; },
    setStatus: (message, tone) => status.push([message, tone]), locateLightSourceLabel: () => "synthetic enclosure",
    sendScopedRequest: async (_path, {body}) => { sent.push(JSON.parse(body)); if (reply instanceof Error) throw reply; return reply; },
    applySnapshot() {}, invalidateHistoryCaches() {}, invalidateSmartRequests() {}, resetSasFabricData() {}, renderScopeAvailability() {},
    fetchStorageViewRuntime() {}, scheduleSmartPrefetch() {}, renderStorageViewRuntimeStatus() {},
  });
  detailLightNotice.scrollIntoView = () => scrolls.push("notice");
  const light = (action, fields = {}) => {
    const on = action === "IDENTIFY";
    reply = fields instanceof Error ? fields : {ok: true, slot: 0, requested_active: on, identify_active: on, confirmed: true, ...fields};
    return c.sendLedAction(action);
  };
  const shown = () => detailLightNotice.textContent;
  return {c, state, slot, status, scrolls, sent, refreshes, light, shown};
}
const NOTICE = "Bay 00: synthetic notice.";

test("a light reply shows its warning once in the status line and below the buttons, and only a tap scrolls", async () => {
  const f = lightNoticeFixture();
  await f.light("IDENTIFY", {warning: NOTICE});
  assert.equal(f.shown(), NOTICE);
  assert.deepEqual([f.status.at(-1)[0].endsWith(NOTICE), f.status.at(-1)[1]], [true, "warning"]);
  assert.deepEqual(f.scrolls, ["page", "notice"]);
  f.c.showLightNotice();
  assert.deepEqual(f.scrolls, ["page", "notice"]);
  await f.light("IDENTIFY", new Error("synthetic"));
  assert.equal(f.shown(), NOTICE, "a failed request says nothing new about the light");
  assert.equal(f.status.at(-1)[1], "error");
  await f.light("CLEAR");
  assert.equal(f.shown(), "");
  await f.light("IDENTIFY", {confirmed: false});
  assert.match(f.shown(), /did not confirm/);
  await f.light("IDENTIFY");
  assert.deepEqual([f.shown(), f.status.at(-1)[1]], ["", undefined]);
  await f.light("IDENTIFY", new Error("synthetic"));
  assert.match(f.shown(), /Could not change/);
});

test("a light tells the server which disk the page shows, and an outdated page only says so", async () => {
  for (const [name, changes, fields, noted] of [
    ["another disk", {}, {warning: NOTICE, page_outdated: true}, true],
    ["perhaps another disk", {}, {page_outdated: true}, true],
    ["the same disk", {}, {}, false],
    ["another disk, with unsaved changes in the bay form", {mappingFormDirty: true}, {warning: NOTICE, page_outdated: true}, true],
    ["another disk, on a shelf the page has left", {left: true}, {warning: NOTICE, page_outdated: true}, false],
    ["another disk that the page has read meanwhile", {read: true}, {warning: NOTICE, page_outdated: true}, false],
  ]) {
    const f = lightNoticeFixture();
    f.slot.serial = "SER-A";
    f.state.snapshot.slots = [f.slot];
    f.state.mappingFormDirty = Boolean(changes.mappingFormDirty);
    const press = f.light("IDENTIFY", fields);
    if (changes.left) f.state.selectedEnclosureId = "two";
    if (changes.read) f.state.snapshot = {...f.state.snapshot, slots: [{...f.slot, serial: "SER-B"}]};
    await press;
    assert.deepEqual(f.sent, [{action: "IDENTIFY", shown_serial: "SER-A"}], name);
    assert.equal(Boolean(f.state.inventoryCheckMissed), noted, name);
    assert.deepEqual(f.refreshes, [], "no read of its own, which could overtake one that the page needs");
    if (noted && fields.warning) assert.equal(f.shown(), NOTICE);
  }
  const f = lightNoticeFixture();
  await f.light("CLEAR");
  assert.deepEqual(f.sent, [{action: "CLEAR", shown_serial: null}]);
});

test("the light notice belongs to one bay and a late reply for another bay leaves it alone", async () => {
  for (const move of [{selectedSlot: 1}, {selectedSlot: null}, {selectedEnclosureId: "two"}, {selectedSystemId: "b"}, {selectedStorageViewRuntimeId: "view"}]) {
    const f = lightNoticeFixture();
    await f.light("IDENTIFY", {warning: NOTICE});
    const written = f.status.length;
    Object.assign(f.state, move);
    f.c.showLightNotice();
    assert.equal(f.shown(), "");
    assert.equal(f.status.length, written, "the notice does not touch the status line");
  }
  const f = lightNoticeFixture();
  const late = f.light("IDENTIFY", {warning: NOTICE});
  f.state.selectedSlot = 1;
  f.state.lightNotice = {scope: f.c.currentUiScopeKey(), view: "", slot: 1, text: "Bay 01: other notice.", tone: "warning"};
  await late;
  f.c.showLightNotice();
  assert.equal(f.shown(), "Bay 01: other notice.");
  assert.ok(f.status.at(-1)[0].endsWith(NOTICE));
  assert.deepEqual(f.scrolls, []);
  assert.match(helpers.functionSource(source, "renderDetail"), /^\s*function renderDetail\(\) \{\s*showLightNotice\(\);/);
  assert.doesNotMatch(helpers.functionSource(source, "setStatus"), /[lL]ightNotice/);
});

for (const [name, {before = false, clears = true, warning = null, lit = false, stale = false, tappedAgain = false}, stays] of [
  ["a save that turned the light off", {}, false],
  ["the same, with an old reading", {stale: true, lit: true}, false],
  ["a save that leaves the light alone", {clears: false, lit: true}, true],
  ["a save that failed to turn the light off", {warning: "Synthetic light warning.", lit: true}, true],
  ["the same, with an old reading", {warning: "Synthetic light warning.", stale: true, lit: true}, true],
  ["a save after which the light still reads as on", {lit: true}, true],
  ["a save that started before the light", {before: true, lit: true}, true],
  ["a save before the light was tapped again", {tappedAgain: true, lit: true}, true],
]) {
  test(`light notice after ${name}: ${stays ? "stays" : "goes"}`, async () => {
    const f = lightNoticeFixture();
    if (!before) await f.light("IDENTIFY", {warning: NOTICE});
    const save = f.c.captureMutationContext("saveMapping");
    if (clears) save.clearsNotice = f.state.lightNotice;
    if (before || tappedAgain) await f.light("IDENTIFY", {warning: NOTICE});
    const old = "Synthetic old reading.";
    f.c.applyMappingChangeSnapshot(save, {
      ok: true, mapping: {slot: 0}, warning: [warning, stale && old].filter(Boolean).join(" ") || null,
      snapshot: {warnings: stale ? [old] : [], slots: [{slot: 0, identify_active: lit}]},
    });
    assert.equal(f.shown(), stays ? NOTICE : "");
  });
}

test("a save remembers the light notice only when it also turns the light off", () => {
  assert.match(helpers.functionSource(source, "saveMapping"), /if \(payload\.clear_identify_after_save\) mutation\.clearsNotice = state\.lightNotice;/);
});
