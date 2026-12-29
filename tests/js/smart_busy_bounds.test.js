"use strict";

// #1999: a server that answers "still refreshing" (503 with Retry-After) must
// not be asked without end, whatever way the page reads SMART. The page's own
// functions run here on a virtual clock, for 20 minutes per case.
//
// Print the whole table: SMART_BUSY_TABLE=1 node tests/js/smart_busy_bounds.test.js
// For another commit:    SMART_SOURCE_REVISION=<commit> SMART_BUSY_TABLE=1 node ...

const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const { mainPageSource } = require("./helpers/main_page_source");

const revision = process.env.SMART_SOURCE_REVISION;
const APP_SOURCE = revision
  ? execFileSync("git", ["show", `${revision}:app/static/app.js`], { cwd: path.resolve(__dirname, "../.."), encoding: "utf8", maxBuffer: 1e8 })
  : mainPageSource();

// Functions of the page are indented by two spaces and end with "  }".
function functionSource(name) {
  return APP_SOURCE.match(new RegExp(`^  (?:async )?function ${name}\\([\\s\\S]*?^  }$`, "m"))?.[0] ?? "";
}

const FUNCTIONS = [
  "scheduleAutoRefresh", "cancelAutoRefreshTimer", "handleAutoRefreshVisibilityChange", "autoRefreshPauseReason",
  "scheduleSmartPrefetch", "runSmartPrefetch", "currentSmartPrefetchScopeKey", "shouldUseSingleSmartPrefetchRequest",
  "requestSmartBatchForSlots", "applySmartPrefetchPayload", "applySmartPrefetchError", "candidateSlotsForSmartPrefetch",
  "smartEntryNeedsRead", "startSmartRead", "settleSmartRead", "readBusySmartLater", "isSmartEntryCurrent", "isSmartEntryInFlight",
  "slotOccupancy", "smartSummaryAgeMs", "getSmartSummaryEntry", "smartSummaryRequestSignal", "isSmartSummaryTimeout", "smartSummaryFailureMessage",
  "busyReadRetryDelayMs", "busyReadRetryMessage", "retryBusyRead", "waitMs", "smartPrefetchPending", "ensureSmartSummaryOnInteraction",
  "ensureSmartSummary", "getSelectedLiveSlot", "readStorageViewSmart", "ensureStorageViewSmartSummary",
];
const MINUTE = 60_000;
const TTL_MS = 300_000;

function openPage({ strategy = "auto", bays = 3, retryAfter = 1, busyUntil = Infinity, timeoutCalls = [], refreshSeconds = 30, view = null }) {
  const clock = { now: 1_000_000, timers: [], id: 0 };
  const start = clock.now;
  const calls = [];
  const readAt = {};
  const window = {
    setTimeout(run, delay = 0) { clock.timers.push({ at: clock.now + delay, id: ++clock.id, run }); return clock.id; },
    clearTimeout(id) { clock.timers = clock.timers.filter((timer) => timer.id !== id); },
  };
  const answer = async (url, slots) => {
    const attempt = calls.push({ at: clock.now - start, url, slots });
    await new Promise((resolve) => window.setTimeout(resolve, 50));
    if (timeoutCalls.includes(attempt)) throw Object.assign(new Error("cold read"), { name: "TimeoutError" });
    if (clock.now - start < busyUntil) {
      throw Object.assign(new Error("The inventory is still refreshing. Try again in a moment."), { status: 503, retryAfterSeconds: retryAfter });
    }
    slots.forEach((slot) => { readAt[slot] ??= clock.now - start; });
    return url.includes("smart-batch")
      ? { summaries: slots.map((slot) => ({ slot, summary: { available: true, temperature_c: 30 } })) }
      : { available: true, temperature_c: 30 };
  };
  const slotOf = (url) => Number(url.match(/slots\/(\d+)\//)?.[1]);
  const state = {
    autoRefresh: refreshSeconds > 0, snapshotMode: false, storageViewsOutdated: false, smartSummaries: {}, smartSummaryGeneration: 1,
    smartPrefetchTimerId: null, smartPrefetchRunning: false, smartPrefetchToken: 0, smartPrefetchScopeKey: null,
    selectedStorageViewRuntimeId: view?.id || "", selectedSlot: null, hoveredSlot: null, heatmap: { enabled: Boolean(view) },
    snapshot: { slots: view ? [] : Array.from({ length: bays }, (_, slot) => ({ slot, present: true, device_name: `sd${slot}`, serial: `SANITIZED-${slot}` })) },
  };
  const nothing = () => {};
  const page = vm.createContext({
    state, window, document: { hidden: false }, console: { debug: nothing, error: nothing }, Date: { now: () => clock.now }, URLSearchParams, encodeURIComponent,
    renderTimingSurfaces: nothing, ensureTimingTick: nothing, mappingEditorHasUnsavedChanges: () => false, mutationContextIsCurrent: nothing,
    AbortSignal: { timeout: () => null },
    SMART_SUMMARY_CACHE_TTL_MS: TTL_MS, SMART_SUMMARY_REQUEST_TIMEOUT_MS: 15000, SMART_BATCH_REQUEST_TIMEOUT_MS: 60000,
    SMART_BUSY_PAUSE_MS: Number(APP_SOURCE.match(/const SMART_BUSY_PAUSE_MS = (\d+);/)?.[1]),
    SMART_PREFETCH_DELAY_MS: 120, SMART_PREFETCH_STRATEGY: strategy, SMART_PREFETCH_SINGLE_THRESHOLD: 128, SMART_PREFETCH_CHUNK_SIZE: 24,
    STORAGE_VIEW_SMART_READS: 3, SMART_PREFETCH_BATCH_CONCURRENCY: 2, SMART_BATCH_REQUEST_MAX_CONCURRENCY: 12, BUSY_READ_RETRY_LIMIT: 3, BUSY_READ_RETRY_MAX_DELAY_MS: 10000,
    getSmartCacheKey: (slot) => slot?.serial ?? null, getPreloadedSmartSummariesForEnclosureId: () => ({}), currentLiveEnclosureId: () => "enc",
    getStorageViewSmartCacheKey: (owner, slot) => `${owner.id}|${slot.slot_index}`, getSelectedStorageViewRuntime: () => (state.selectedStorageViewRuntimeId === view?.id ? view : null),
    getLiveBackedStorageViewSlot: () => null, getSelectedStorageViewRuntimeSlot: () => null, getSlotById: () => null, buildSelectionParams: () => new URLSearchParams(),
    slotAccessibleName: nothing, buildStorageViewRuntimeTooltip: nothing, refreshGridTileAriaLabel: nothing, refreshHeatmapTileOverlays: nothing,
    updateSmartPrefetchViews: nothing, logSmartPrefetchFailure: nothing, completeUiPerfSmart: nothing, refreshHoveredTooltip: nothing, renderDetail: nothing,
    sendScopedRequest: (url, options) => answer(url, options.body ? JSON.parse(options.body).slots : [slotOf(url)]),
    fetchJson: (url) => answer(url, [slotOf(url)]),
  });
  vm.runInContext(FUNCTIONS.map(functionSource).join("\n"), page);

  async function runUntil(ms) {
    for (;;) {
      await new Promise((resolve) => setImmediate(resolve));
      const next = clock.timers.sort((a, b) => a.at - b.at || a.id - b.id)[0];
      if (!next || next.at > start + ms) break;
      clock.timers.shift();
      clock.now = Math.max(clock.now, next.at);
      next.run();
    }
    clock.now = start + ms;
  }
  // refreshSnapshot() ends with this call; the inventory itself is unchanged.
  // A heat map also asks for the slots of the open view; before readStorageViewSmart it asked for all at once.
  const readView = page.readStorageViewSmart || ((owner, slots) => slots.forEach((slot) => { void page.ensureStorageViewSmartSummary(owner, slot); }));
  const refresh = () => { page.scheduleSmartPrefetch(); if (view) void readView(view, [...view.slots]); };
  page.refreshSnapshot = refresh;
  const visibility = (hidden) => {
    Object.assign(page.document, { hidden, visibilityState: hidden ? "hidden" : "visible" });
    page.handleAutoRefreshVisibilityChange();
  };
  if (refreshSeconds) for (let at = refreshSeconds * 1000; at <= 20 * MINUTE; at += refreshSeconds * 1000) window.setTimeout(refresh, at);
  refresh();
  const total = view ? view.slots.length : bays;
  return { page, state, calls, readAt, runUntil, refresh, visibility, clock, total, allRead: () => Object.keys(readAt).length === total };
}

const savedView = (size) => ({ id: "view", slots: Array.from({ length: size }, (_, slot_index) => ({ slot_index })) });
const MODES = ["single", "chunked", "auto"];
const SIZES = [3, 60, 150, 400];

async function printTable() {
  for (const refreshSeconds of [30, 15, 0]) {
    for (const busyUntil of [2 * MINUTE, Infinity]) {
      console.log(`\n${refreshSeconds ? `refresh every ${refreshSeconds} s` : "automatic refresh off"}, ${busyUntil === Infinity ? "busy for good" : "busy for 2 minutes"}: requests in 20 minutes (all read after)`);
      console.log(`| Mode | Retry-After | ${SIZES.map((bays) => `${bays} bays`).join(" | ")} |`);
      for (const strategy of [...MODES, "view"]) {
        for (const retryAfter of [1, 5, 10, null]) {
          const cells = [];
          for (const bays of SIZES) {
            const h = openPage({ strategy, bays, retryAfter, busyUntil, refreshSeconds, view: strategy === "view" ? savedView(bays) : null });
            await h.runUntil(20 * MINUTE);
            const last = Math.max(...Object.values(h.readAt));
            cells.push(`${h.calls.length}${busyUntil === Infinity ? "" : h.allRead() ? ` (${Math.round(last / 1000)} s)` : ` (${Object.keys(h.readAt).length} read)`}`);
          }
          console.log(`| ${strategy} | ${retryAfter ?? "none"} | ${cells.join(" | ")} |`);
        }
      }
    }
  }
}

const FULL_RUN = 4; // one request and three retries
const WORKERS = 2;

if (process.env.SMART_BUSY_TABLE) {
  void printTable();
} else {
  for (const strategy of MODES) {
    test(`${strategy}: a server that is busy for good gets a fixed number of requests for each refresh`, async () => {
      for (const bays of SIZES) {
        for (const retryAfter of [1, 5, 10]) {
          const chunks = strategy === "single" || (strategy === "auto" && bays <= 128) ? 1 : Math.ceil(bays / 24);
          const run = FULL_RUN * Math.min(WORKERS, chunks);
          const label = `${bays} bays, Retry-After ${retryAfter}`;

          const once = openPage({ strategy, bays, retryAfter, refreshSeconds: 0 });
          once.state.autoRefresh = true; // the next refresh is still far away
          await once.runUntil(20 * MINUTE);
          assert.equal(once.calls.length, run, `${label}: one refresh`);

          const auto = openPage({ strategy, bays, retryAfter });
          await auto.runUntil(20 * MINUTE);
          assert.ok(auto.calls.length <= run + 40 * Math.min(WORKERS, chunks), `${label}: ${auto.calls.length} requests in 41 refreshes`);

          const off = openPage({ strategy, bays, retryAfter, refreshSeconds: 0 });
          await off.runUntil(20 * MINUTE);
          assert.equal(off.calls.length, run + Math.min(WORKERS, chunks), `${label}: automatic refresh off`);
          assert.equal(off.clock.timers.length, 0, `${label}: nothing is left waiting`);
          const pause = off.calls[run].at - off.calls[run - 1].at;
          assert.ok(pause >= MINUTE, `${label}: the later attempt came after ${pause} ms`);
          assert.ok(Object.values(off.state.smartSummaries).every((entry) => entry.transient && !entry.readAt), `${label}: no answer is kept as a reading`);
        }
      }
    });

    test(`${strategy}: every disk is read once after the server has recovered`, async () => {
      for (const bays of SIZES) {
        const auto = openPage({ strategy, bays, busyUntil: 2 * MINUTE });
        await auto.runUntil(2 * MINUTE + 5000);
        assert.ok(auto.allRead(), `${bays} bays: the next refresh reads all`);
        const good = auto.calls.filter((call) => call.at >= 2 * MINUTE).flatMap((call) => call.slots);
        assert.deepEqual(good.sort((a, b) => a - b), Array.from({ length: bays }, (_, slot) => slot), `${bays} bays: each once`);

        const later = openPage({ strategy, bays, busyUntil: 30_000, refreshSeconds: 0 });
        await later.runUntil(20 * MINUTE);
        assert.ok(later.allRead(), `${bays} bays: the later attempt reads all`);
      }
    });
  }

  test("mixed and all-busy batches keep exactly one timeout retry", async () => {
    for (const busy of [1, 24]) {
      for (const timeoutCalls of [[1], [1, 2]]) {
        const h = openPage({ bays: 24, refreshSeconds: 0, busyUntil: 0, timeoutCalls });
        for (const slot of h.state.snapshot.slots.slice(0, busy)) {
          h.state.smartSummaries[slot.serial] = { transient: true, retryNotBefore: 0 };
        }
        await h.runUntil(1000);
        assert.equal(h.calls.length, 1);
        await h.runUntil(5000);
        assert.deepEqual(h.calls.map(c => c.slots.length), [24, 24]);
        assert.equal(h.allRead(), timeoutCalls.length === 1);
      }
    }
  });

  test("a mixed batch retries a busy reply only for previously fresh bays", async () => {
    const h = openPage({ bays: 24, refreshSeconds: 0, busyUntil: 1000 });
    h.state.smartSummaries[h.state.snapshot.slots[0].serial] = { transient: true, retryNotBefore: 0 };
    await h.runUntil(5000);
    assert.deepEqual(h.calls.map(c => c.slots.length), [24, 23]);
    assert.equal(h.readAt[0], undefined);
    await h.runUntil(2 * MINUTE);
    assert.deepEqual(h.calls.slice(2).map(c => c.slots), [[0]]);
    assert.ok(h.allRead());
  });

  for (const view of [null, savedView(3)]) {
    const kind = view ? "saved" : "live";
    for (const mode of ["hidden", "switched off", "automatic", "visible", "click"]) {
      test(`${kind}: one recovery after a busy reply (${mode})`, async () => {
        const h = openPage({ view, bays: 24, refreshSeconds: 0, busyUntil: 10_000 });
        h.state.autoRefresh = mode === "switched off" || mode === "automatic";
        await h.runUntil(5000);
        assert.equal(h.calls.length, FULL_RUN);
        if (mode === "switched off") {
          h.state.autoRefresh = false;
          h.page.scheduleAutoRefresh();
        }
        if (mode === "click") {
          await h.runUntil(15_000);
          if (view) void h.page.ensureStorageViewSmartSummary(view, view.slots[0]);
          else void h.page.ensureSmartSummaryOnInteraction(h.state.snapshot.slots[0]);
          await h.runUntil(16_000);
          assert.equal(h.calls.length, FULL_RUN + 1);
        }
        if (mode === "hidden" || mode === "automatic") {
          h.visibility(true);
          await h.runUntil(70_000);
          assert.equal(h.calls.length, FULL_RUN);
          h.visibility(false);
          h.visibility(false);
        }
        await h.runUntil(3 * MINUTE);
        assert.equal(h.calls.length, FULL_RUN + (view ? h.total : mode === "click" ? 2 : 1));
        const recovered = h.calls.slice(FULL_RUN).flatMap(c => c.slots);
        assert.deepEqual(recovered.sort((a, b) => a - b), Array.from({ length: h.total }, (_, i) => i));
        assert.ok(h.allRead());
      });
    }

    test(`${kind}: automatic refresh owns the next attempt, even when hidden`, async () => {
      const h = openPage({ view, refreshSeconds: 0 });
      h.state.autoRefresh = true;
      await h.runUntil(5000);
      assert.equal(h.calls.length, FULL_RUN);
      assert.equal(h.clock.timers.length, 0);
      h.page.document.hidden = true;
      h.state.autoRefresh = false;
      await h.runUntil(2 * MINUTE);
      assert.equal(h.calls.length, FULL_RUN);
      h.page.document.hidden = false;
      h.refresh();
      await h.runUntil(2 * MINUTE + 5000);
      assert.equal(h.calls.length, FULL_RUN + 1);
      h.page.document.hidden = true;
      await h.runUntil(4 * MINUTE);
      assert.equal(h.calls.length, FULL_RUN + 1);
      h.page.document.hidden = false;
      if (view) void h.page.ensureStorageViewSmartSummary(view, view.slots[0]);
      else void h.page.ensureSmartSummaryOnInteraction(h.state.snapshot.slots[0]);
      h.page.document.hidden = true;
      await h.runUntil(5 * MINUTE);
      assert.equal(h.calls.length, FULL_RUN + 2);
    });

    test(`${kind}: an hour's Retry-After cannot lock out a click past five minutes`, async () => {
      const h = openPage({ view, refreshSeconds: 0, retryAfter: 3600, busyUntil: MINUTE });
      h.state.autoRefresh = true;
      await h.runUntil(MINUTE);
      const click = () => view ? h.page.ensureStorageViewSmartSummary(view, view.slots[0])
        : h.page.ensureSmartSummaryOnInteraction(h.state.snapshot.slots[0]);
      void click();
      await h.runUntil(2 * MINUTE);
      assert.equal(h.calls.length, FULL_RUN);
      h.page.document.hidden = true;
      await h.runUntil(6 * MINUTE);
      assert.equal(h.calls.length, FULL_RUN);
      h.page.document.hidden = false;
      void click();
      await h.runUntil(7 * MINUTE);
      assert.equal(h.calls.length, FULL_RUN + 1);
      assert.equal(h.readAt[0], 6 * MINUTE + 50);
    });
  }

  test("a click reads a busy bay at once, also while the later attempt is waiting", async () => {
    const h = openPage({ strategy: "chunked", bays: 60, busyUntil: 10_000, refreshSeconds: 0 });
    await h.runUntil(20_000);
    const before = h.calls.length;
    void h.page.ensureSmartSummaryOnInteraction(h.state.snapshot.slots[40]);
    await h.runUntil(21_000);
    assert.deepEqual(h.calls.slice(before).map((call) => call.url), ["/api/slots/40/smart"]);
    assert.equal(h.readAt[40], 20_050);
  });

  test("a refresh during the wait still leaves one later attempt", async () => {
    const h = openPage({ strategy: "chunked", bays: 60, retryAfter: 10, busyUntil: 40_000, refreshSeconds: 0 });
    await h.runUntil(32_000);
    h.refresh(); // inside Retry-After: nothing may be asked yet
    await h.runUntil(39_000);
    assert.equal(h.calls.length, FULL_RUN * WORKERS);
    await h.runUntil(20 * MINUTE);
    assert.ok(h.allRead());
  });

  test("a busy view slot stops the view's other reads, and all are read later", async () => {
    const busy = openPage({ view: savedView(60) });
    await busy.runUntil(20 * MINUTE);
    assert.ok(busy.calls.length <= FULL_RUN + 40, `${busy.calls.length} requests`);
    const off = openPage({ view: savedView(60), refreshSeconds: 0 });
    await off.runUntil(20 * MINUTE);
    assert.equal(off.calls.length, FULL_RUN + 1);
    for (const refreshSeconds of [30, 0]) {
      const h = openPage({ view: savedView(60), busyUntil: 20_000, refreshSeconds });
      await h.runUntil(20 * MINUTE - TTL_MS);
      assert.ok(h.allRead(), `refresh ${refreshSeconds}`);
    }
  });

  test("a view that was left is not asked for again", async () => {
    const h = openPage({ view: savedView(60), refreshSeconds: 0 });
    await h.runUntil(500);
    assert.equal(h.calls.length, 1);
    h.state.selectedStorageViewRuntimeId = "other";
    await h.runUntil(20 * MINUTE);
    assert.equal(h.calls.length, 1);
  });
}
