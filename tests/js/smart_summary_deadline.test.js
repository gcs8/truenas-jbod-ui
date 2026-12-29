"use strict";

// #1161: main-page single-bay and saved-view SMART summary reads carry
// the same native deadline as Storage Fabric. A read that misses it settles as
// unavailable with a Retry button and releases its bay, instead of keeping
// ownership with an endless Loading. qa/smart-browser-ownership.spec.js proves
// the browser behavior; this file pins the shared deadline and the settle rules.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/app.js"), "utf8");
const FABRIC_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/sas_fabric_view.js"), "utf8");

function functionSource(name) {
  const match = APP_SOURCE.match(new RegExp(`^  (?:async )?function ${name}\\([\\s\\S]*?^  }`, "m"));
  assert.ok(match, `function ${name} must exist`);
  return match[0];
}

function deadline(source, name = "SMART_SUMMARY_REQUEST_TIMEOUT_MS") {
  const match = source.match(new RegExp(`const ${name} = (\\d+);`));
  assert.ok(match, `${name} must be declared`);
  return Number(match[1]);
}

function timeoutError() {
  return new DOMException("signal timed out", "TimeoutError");
}

function load(names, bindings = {}) {
  const context = vm.createContext({
    AbortSignal, DOMException, Math, Number, Boolean, String, Date,
    SMART_SUMMARY_REQUEST_TIMEOUT_MS: deadline(APP_SOURCE),
    SMART_BATCH_REQUEST_TIMEOUT_MS: deadline(APP_SOURCE, "SMART_BATCH_REQUEST_TIMEOUT_MS"),
    SMART_SUMMARY_CACHE_TTL_MS: 300000,
    state: { snapshotMode: false, smartSummaries: {}, smartSummaryGeneration: 1, hoveredSlot: null, selectedSlot: null, heatmap: { enabled: false } },
    refreshHoveredTooltip: () => {},
    renderDetail: () => {},
    refreshHeatmapTileOverlays: () => {},
    scheduleHeatmapTileOverlayRefresh: () => {},
    getSmartCacheKey: (slot) => `system|enc|${slot.slot}`,
    getSelectedLiveSlot: () => null, waitMs: async () => {}, BUSY_READ_RETRY_LIMIT: 3, BUSY_READ_RETRY_MAX_DELAY_MS: 10000,
    ...bindings,
  });
  require("./helpers/page_request")(context);
  const helpers = ["smartSummaryRequestSignal", "isSmartSummaryTimeout", "smartSummaryFailureMessage", "smartSummaryAgeMs", "isSmartEntryCurrent", "isSmartEntryInFlight",
    "smartEntryNeedsRead", "startSmartRead", "settleSmartRead", "busyReadRetryDelayMs", "retryBusyRead"];
  vm.runInContext([...new Set([...helpers, ...names])].map(functionSource).join("\n"), context, { filename: "app.js" });
  return context;
}

test("a slot failure in a successful batch explains the kept result", () => {
  const tools = require("../../app/static/app_smart_formatters.js");
  const page = load(["applySmartPrefetchPayload", "buildSmartNoteText"], {
    AppSmartFormatters: tools, ...tools, formatTimestamp: String, window: { requestAnimationFrame() {} },
  });
  const disk = { serial: "SANITIZED-A", state: "unknown" };
  const answer = summary => page.applySmartPrefetchPayload([{ slot: 0, cacheKey: "a", owner: page.startSmartRead("a") }],
    { summaries: [{ slot: 0, summary }] });
  answer({ ...disk, available: true, smart_health_status: "PASSED", health_read_at: 10, health_age_ms: 0 });
  answer({ available: false, message: "SMART data collection over SSH failed." });
  const kept = page.state.smartSummaries.a;
  assert.equal(kept.readAt, 10);
  assert.equal(kept.data.smart_health_status, "PASSED");
  assert.match(page.buildSmartNoteText(disk, kept), /Latest SMART read: SMART data collection over SSH failed/);
  answer({ available: true, smart_health_status: "STANDBY" });
  assert.match(page.buildSmartNoteText(disk, page.state.smartSummaries.a), /Latest SMART read: STANDBY/);
  answer({ available: true, unread_fields: ["smart_health_status"] });
  assert.match(page.buildSmartNoteText(disk, page.state.smartSummaries.a), /Latest SMART read: Health not read/);
});

test("batch pickups repaint Heat Map once, with every new measurement, only while shown", async () => {
  const paints = [];
  const page = load(["applySmartPrefetchPayload"], {
    scheduleHeatmapTileOverlayRefresh: () => paints.push(Object.values(page.state.smartSummaries).map(entry => entry.data.temperature_c)),
  });
  const pickUp = async () => {
    const slots = [0, 1].map(slot => ({ slot, cacheKey: slot, owner: page.startSmartRead(slot) }));
    page.applySmartPrefetchPayload(slots, { summaries: slots.map(({ slot }) => ({ slot, summary: {
      available: true, temperature_c: 30, pickup: Promise.resolve({ available: true, temperature_c: 70 + slot }),
    } })) });
    await new Promise(resolve => setImmediate(resolve));
  };
  page.state.heatmap.enabled = true;
  await pickUp();
  assert.deepEqual(paints, [[70, 71]]);
  page.state.heatmap.enabled = false;
  await pickUp();
  assert.equal(paints.length, 1);
});

test("Smart-Pickup owns the recursive fetchJson deadline, even after the first signal expires", async () => {
  for (const batch of [false, true]) {
    const first = new AbortController(), pickup = new AbortController(), calls = [], deadlines = [];
    const stale = { refresh_pending: true, temperature_c: 31 };
    const page = load(["fetchJson"], {
      AbortSignal: { any: AbortSignal.any, timeout(ms) { deadlines.push(ms); return pickup.signal; } },
      setInterval: assert.fail,
      fetch: async (url, options) => {
        calls.push(options);
        if (options.headers["Smart-Pickup"]) return new Promise(() => {});
        return { ok: true, json: async () => batch ? { summaries: [{ slot: 0, summary: stale }] } : stale };
      },
    });
    vm.runInContext(fs.readFileSync(path.join(ROOT, "app/static/app_smart_formatters.js"), "utf8"), page);
    await page.fetchJson(batch ? "/api/slots/smart-batch" : "/api/slots/0/smart", {
      method: batch ? "POST" : "GET", signal: first.signal,
    });
    assert.deepEqual(deadlines, [batch ? 30000 : 15000]);
    assert.equal(calls[1].headers["Smart-Pickup"], "true");
    first.abort(timeoutError());
    assert.equal(calls[1].signal.aborted, false);
    pickup.abort(timeoutError());
    assert.equal(calls[1].signal.reason.name, "TimeoutError");
    assert.equal(await stale.pickup, batch ? undefined : null);
    assert.equal(stale.temperature_c, 31);
    assert.equal(calls.length, 2);
  }
});

test("816 bays share two pickup connections and leave Locate independent", async () => {
  const document = { hidden: false };
  let release, open = 0, peak = 0, started = 0, located = false;
  const gate = new Promise(resolve => { release = resolve; });
  const page = load(["fetchJson"], { AbortController, document, fetch: async (url, { headers }) => {
    if (url.endsWith("/led")) located = true;
    if (headers["Smart-Pickup"]) {
      started++;
      peak = Math.max(peak, ++open);
      await gate;
      open--;
    }
    return { ok: true, json: async () => ({ summaries: [{ slot: 0, summary: { refresh_pending: true } }] }) };
  } });
  vm.runInContext(fs.readFileSync(path.join(ROOT, "app/static/app_smart_formatters.js"), "utf8"), page);
  const batch = () => page.fetchJson("/api/slots/smart-batch", { method: "POST" });
  const packets = await Promise.all(Array.from({ length: 816 / 24 }, batch));
  await page.fetchJson("/api/slots/0/led", { method: "POST" });
  assert.equal(located, true);
  document.hidden = true;
  release();
  await Promise.all(packets.map(p => p.summaries[0].summary.pickup));
  await batch();
  assert.equal(peak, 2);
  assert.equal(started, 2, "no queued or new pickup starts while hidden");
});

test("main page and Storage Fabric share one SMART summary deadline", () => {
  assert.equal(deadline(APP_SOURCE), deadline(FABRIC_SOURCE));
  assert.ok(deadline(APP_SOURCE) > 0);
  assert.match(FABRIC_SOURCE, /signal: AbortSignal\.timeout\(SMART_SUMMARY_REQUEST_TIMEOUT_MS\)/);
  assert.doesNotMatch(FABRIC_SOURCE, /AbortSignal\.timeout\(\d/);
});

test("every main-page SMART summary read passes a fresh deadline signal", () => {
  for (const name of ["ensureSmartSummary", "ensureStorageViewSmartSummary"]) {
    assert.match(functionSource(name), /signal: smartSummaryRequestSignal\(\)/, name);
  }
  assert.match(functionSource("requestSmartBatchForSlots"), /signal: smartSummaryRequestSignal\(SMART_BATCH_REQUEST_TIMEOUT_MS\)/);
  const context = load([]);
  const first = context.smartSummaryRequestSignal();
  const second = context.smartSummaryRequestSignal();
  assert.ok(first instanceof AbortSignal);
  assert.notEqual(first, second);
  assert.equal(first.aborted, false);
});

test("a single-bay read that misses its deadline settles unavailable and releases the bay", async () => {
  const requests = [];
  const context = load(["ensureSmartSummary"], {
    sendScopedRequest: async (url, options) => { requests.push({ url, options }); throw timeoutError(); },
  });
  const slot = { slot: 3 };
  await context.ensureSmartSummary(slot);
  assert.equal(requests.length, 1);
  assert.ok(requests[0].options.signal instanceof AbortSignal);
  const entry = context.state.smartSummaries["system|enc|3"];
  assert.equal(entry.loading, false);
  assert.equal(entry.refreshing, false);
  assert.equal(entry.timedOut, true);
  assert.equal(entry.data.available, false);
  assert.match(entry.data.message, /did not answer within 15 s/);
  assert.equal(context.isSmartEntryInFlight(entry), false);
  // Ordinary renders do not hammer a hung disk: the settled timeout follows
  // the normal SMART cache interval until Retry or expiry.
  await context.ensureSmartSummary(slot);
  assert.equal(requests.length, 1);
});

test("a timed-out refresh keeps the last reading; other failures are not marked timed out", async () => {
  let failure = timeoutError();
  const context = load(["ensureSmartSummary"], {
    sendScopedRequest: async () => { throw failure; },
  });
  const key = "system|enc|4";
  context.state.smartSummaries[key] = { loading: false, refreshing: false, data: { available: true, temperature_c: 40 }, requestedAt: 1 };
  await context.ensureSmartSummary({ slot: 4 });
  assert.equal(context.state.smartSummaries[key].data.temperature_c, 40);
  assert.equal(context.state.smartSummaries[key].timedOut, true);

  failure = new Error("Request failed with 500");
  context.state.smartSummaries[key].requestedAt = 1;
  await context.ensureSmartSummary({ slot: 4 });
  assert.equal(context.state.smartSummaries[key].timedOut, undefined);
});

test("a batch that misses its deadline settles its owned bays as timed out", () => {
  const context = load(["applySmartPrefetchPayload", "applySmartPrefetchError", "buildSmartNoteText"]);
  const owned = { loading: true, refreshing: false, data: null, generation: 1 };
  const replaced = { loading: true, refreshing: false, data: null, generation: 1 };
  context.state.smartSummaries = { a: owned, b: { loading: true } };
  context.applySmartPrefetchError([{ slot: 0, cacheKey: "a", owner: owned }, { slot: 1, cacheKey: "b", owner: replaced }], timeoutError());
  assert.equal(context.state.smartSummaries.a.timedOut, true);
  assert.equal(context.state.smartSummaries.a.loading, false);
  assert.match(context.state.smartSummaries.a.data.message, /did not answer within 60 s/);
  const previous = { refreshing: true, data: { available: true, temperature_c: 42 } };
  context.state.smartSummaries.c = previous;
  context.applySmartPrefetchError([{ slot: 2, cacheKey: "c", owner: previous }], timeoutError());
  assert.match(context.buildSmartNoteText({}, context.state.smartSummaries.c), /within 60 s; showing the last reading/);
  // A newer owner is never overwritten.
  assert.deepEqual(context.state.smartSummaries.b, { loading: true });
});

test("Retry re-requests only a settled timeout, never an in-flight owner", () => {
  const calls = [];
  const context = load(["retryDetailSmartSummary"]);
  const settled = { loading: false, refreshing: false, timedOut: true, requestedAt: Date.now(), data: { available: false } };
  context.state.detailSmartRetry = { entry: settled, ensureSmart: () => calls.push("ensure") };
  context.retryDetailSmartSummary();
  assert.deepEqual(calls, ["ensure"]);
  assert.equal(settled.requestedAt, 0);
  assert.equal(context.isSmartEntryCurrent(settled), false);
  assert.equal(context.state.detailSmartRetry, null);

  const inFlight = { loading: true, refreshing: false, timedOut: true, requestedAt: 5 };
  context.state.detailSmartRetry = { entry: inFlight, ensureSmart: () => calls.push("again") };
  context.retryDetailSmartSummary();
  assert.deepEqual(calls, ["ensure"]);
  assert.equal(inFlight.requestedAt, 5);
});

test("single-bay and saved-view stale reads render at once and update when pickup arrives", async () => {
  const tools = require("../../app/static/app_smart_formatters.js");
  const detailStates = [];
  const view = { id: "v1", slots: [{ slot_index: 2, serial: "SANITIZED-2" }] };
  let releaseLive, releaseView;
  const stale = (serial) => ({ available: true, serial, smart_health_status: "PASSED", temperature_c: 31, health_read_at: 10, health_age_ms: 0, refresh_pending: true });
  const fresh = (serial) => ({ available: true, serial, smart_health_status: "FAILED", temperature_c: 44, health_read_at: 20, health_age_ms: 0, refresh_pending: false });
  const ctx = load(["ensureSmartSummary", "ensureStorageViewSmartSummary", "fetchJson"], {
    AbortController, AppSmartFormatters: tools, ...tools, URLSearchParams, encodeURIComponent,
    window: { requestAnimationFrame: (cb) => cb(), setTimeout, clearTimeout },
    document: { hidden: false },
    paintSmartBays: () => {}, renderSummary: () => {}, renderSearchSummary: () => {},
    scheduleHeatmapTileOverlayRefresh: () => {}, refreshGridTileAriaLabel: () => {},
    slotAccessibleName: () => "", buildStorageViewRuntimeTooltip: () => "",
    getLiveBackedStorageViewSlot: () => null, buildSelectionParams: () => new URLSearchParams(),
    getStorageViewSmartCacheKey: (v, s) => `${v.id}|${s.slot_index}`,
    getSelectedLiveSlot: () => ({ slot: 1 }),
    renderDetail: () => {
      const live = ctx.state.smartSummaries["system|enc|1"]?.data?.smart_health_status;
      const sv = ctx.state.smartSummaries["v1|2"]?.data?.smart_health_status;
      detailStates.push({ live, sv });
    },
    sendScopedRequest: (url, opts) => ctx.fetchJson(url, opts),
    fetch: async (url, opts = {}) => {
      const isPickup = Boolean(opts.headers?.["Smart-Pickup"]);
      if (url.includes("/storage-views/")) {
        if (!isPickup) return { ok: true, status: 200, headers: { get: () => null }, json: async () => stale("SANITIZED-2") };
        return new Promise((resolve) => {
          releaseView = () => resolve({ ok: true, status: 200, headers: { get: () => null }, json: async () => fresh("SANITIZED-2") });
        });
      }
      if (!isPickup) return { ok: true, status: 200, headers: { get: () => null }, json: async () => stale("SANITIZED-1") };
      return new Promise((resolve) => {
        releaseLive = () => resolve({ ok: true, status: 200, headers: { get: () => null }, json: async () => fresh("SANITIZED-1") });
      });
    },
  });
  ctx.state.selectedStorageViewRuntimeId = "v1";
  ctx.state.selectedSlot = 2;
  await ctx.ensureSmartSummary({ slot: 1, serial: "SANITIZED-1" });
  assert.equal(ctx.state.smartSummaries["system|enc|1"].data.smart_health_status, "PASSED", "live bay shows stale at once");
  await new Promise(setImmediate);
  assert.equal(typeof releaseLive, "function", "pickup is still pending");
  releaseLive();
  await new Promise(setImmediate);
  await new Promise(setImmediate);
  assert.equal(ctx.state.smartSummaries["system|enc|1"].data.smart_health_status, "FAILED", "live bay updates when pickup arrives");

  await ctx.ensureStorageViewSmartSummary(view, view.slots[0]);
  assert.equal(ctx.state.smartSummaries["v1|2"].data.smart_health_status, "PASSED", "saved view shows stale at once");
  await new Promise(setImmediate);
  assert.equal(typeof releaseView, "function", "saved view pickup is still pending");
  releaseView();
  await new Promise(setImmediate);
  await new Promise(setImmediate);
  assert.equal(ctx.state.smartSummaries["v1|2"].data.smart_health_status, "FAILED", "saved view updates when pickup arrives");
  assert.ok(detailStates.some((s) => s.live === "PASSED") && detailStates.some((s) => s.live === "FAILED"));
  assert.ok(detailStates.some((s) => s.sv === "PASSED") && detailStates.some((s) => s.sv === "FAILED"));
});

test("Locate light press never waits behind 24 saved-view slots with Heat Map on", async () => {
  const view = { id: "v24", slots: Array.from({ length: 24 }, (_, slot_index) => ({ slot_index, serial: `SANITIZED-${slot_index}` })) };
  let active = 0, peakOpen = 0, openPickups = 0, peakPickups = 0, ledWaitMs = -1;
  const queue = [], releasePickups = [];
  const acquire = () => active < 6 ? (++active, peakOpen = Math.max(peakOpen, active), Promise.resolve(0))
    : new Promise((resolve) => queue.push(() => { active++; peakOpen = Math.max(peakOpen, active); resolve(1); }));
  const release = () => { active--; if (queue.length && active < 6) queue.shift()(); };
  const ctx = load(["readStorageViewSmart", "ensureStorageViewSmartSummary", "readBusySmartLater", "fetchJson"], {
    AbortController, URLSearchParams, encodeURIComponent, document: { hidden: false },
    window: { requestAnimationFrame: (cb) => cb(), setTimeout, clearTimeout },
    STORAGE_VIEW_SMART_READS: 3, SMART_PREFETCH_BATCH_CONCURRENCY: 2, SMART_BATCH_REQUEST_MAX_CONCURRENCY: 12, SMART_BUSY_PAUSE_MS: 60000,
    paintSmartBays: () => {}, renderSummary: () => {}, renderSearchSummary: () => {},
    scheduleHeatmapTileOverlayRefresh: () => {}, refreshGridTileAriaLabel: () => {},
    slotAccessibleName: () => "", buildStorageViewRuntimeTooltip: () => "",
    getLiveBackedStorageViewSlot: () => null, buildSelectionParams: () => new URLSearchParams(),
    getStorageViewSmartCacheKey: (v, s) => `${v.id}|${s.slot_index}`,
    getSelectedStorageViewRuntime: () => view,
    fetch: async (url, opts = {}) => {
      const queued = await acquire();
      const isPickup = Boolean(opts.headers?.["Smart-Pickup"]);
      if (isPickup) { openPickups++; peakPickups = Math.max(peakPickups, openPickups); }
      try {
        if (url.endsWith("/led")) {
          ledWaitMs = queued;
          return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ ok: true }) };
        }
        if (isPickup) {
          await new Promise((resolve) => releasePickups.push(resolve));
          return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ available: true, smart_health_status: "PASSED", temperature_c: 33, health_read_at: 20, health_age_ms: 0 }) };
        }
        await new Promise(setImmediate);
        return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ available: true, smart_health_status: "PASSED", temperature_c: 31, health_read_at: 10, health_age_ms: 0, refresh_pending: true }) };
      } finally {
        if (isPickup) openPickups--;
        release();
      }
    },
  });
  vm.runInContext(fs.readFileSync(path.join(ROOT, "app/static/app_smart_formatters.js"), "utf8"), ctx);
  ctx.state.heatmap.enabled = true;
  ctx.state.selectedStorageViewRuntimeId = "v24";
  const runPromise = ctx.readStorageViewSmart(view, [...view.slots]);
  for (let i = 0; i < 6; i++) await new Promise(setImmediate);
  const smartOpen = peakOpen;
  await ctx.fetchJson("/api/slots/0/led", { method: "POST" });
  assert.equal(ledWaitMs, 0, "Locate light press must not queue behind HTTP/1.1 SMART connections");
  assert.ok(peakPickups <= 2, `background pickups capped at 2 (got ${peakPickups})`);
  assert.equal(smartOpen, 3, "three connections stay free for a refresh, a selected bay and Locate");
  await runPromise;
  for (let i = 0; i < 40; i++) {
    while (releasePickups.length) releasePickups.shift()();
    await new Promise(setImmediate);
  }
});

test("every retry of a busy saved-view read gets its own deadline", async () => {
  const signals = [];
  const view = { id: "v", slots: [] };
  const ctx = load(["ensureStorageViewSmartSummary"], {
    URLSearchParams, encodeURIComponent, buildSelectionParams: () => new URLSearchParams(),
    getStorageViewSmartCacheKey: () => "v|0", getStorageViewSmartSummaryEntry: () => null, getSelectedStorageViewRuntime: () => view,
    getLiveBackedStorageViewSlot: () => null, refreshGridTileAriaLabel: () => {}, buildStorageViewRuntimeTooltip: () => "",
    busyReadRetryMessage: () => "",
    fetchJson: async (_url, { signal }) => {
      signals.push(signal);
      if (signals.length === 1) throw Object.assign(new Error("still refreshing"), { status: 503, retryAfterSeconds: 10 });
      return { available: true };
    },
  });
  ctx.state.selectedStorageViewRuntimeId = "v";
  await ctx.ensureStorageViewSmartSummary(view, { slot_index: 0 });
  assert.equal(signals.length, 2);
  assert.ok(signals[0] instanceof AbortSignal);
  assert.notEqual(signals[0], signals[1]);
});

test("smartSummaryRequestSignal cancels without AbortSignal.any; pickup refreshes tooltip, search count, and clears idle healthTimer", async () => {
  const noAny = { timeout: AbortSignal.timeout.bind(AbortSignal) };
  const ctrl = new AbortController();
  let tooltipCalls = 0, searchCalls = 0;
  const page = load(["applySmartPrefetchPayload", "paintSmartBays"], {
    AbortController, AbortSignal: noAny, DOMException,
    window: { setTimeout, clearTimeout, requestAnimationFrame: (cb) => cb() },
    grid: { querySelectorAll: () => [] },
    getSelectedStorageViewRuntime: () => null,
    paintSmartBays: () => {},
    renderSummary: () => {},
    renderSearchSummary: () => { searchCalls += 1; },
    refreshHoveredTooltip: () => { tooltipCalls += 1; },
  });
  page.state.smartReadController = ctrl;
  const sig = page.smartSummaryRequestSignal(5000);
  assert.equal(sig.aborted, false);
  ctrl.abort("switch");
  assert.equal(sig.aborted, true, "cancellation works without AbortSignal.any");
  page.state.hoveredSlot = 0;
  page.state.search = "SMART";
  const owner = page.startSmartRead("k0");
  page.applySmartPrefetchPayload([{ slot: 0, cacheKey: "k0", owner }], {
    summaries: [{ slot: 0, summary: { available: true, health_read_at: 10, health_age_ms: 0, pickup: Promise.resolve({ available: true, health_read_at: 20, health_age_ms: 0 }) } }],
  });
  await new Promise(setImmediate);
  assert.equal(tooltipCalls, 1, "hovered bay tooltip refreshes on batch pickup");
  assert.ok(searchCalls >= 1, "search summary updates on SMART settle rAF");
  page.state.healthTimer = 99;
  const page2 = load(["paintSmartBays"], {
    window: { setTimeout, clearTimeout },
    grid: { querySelectorAll: () => [] },
    getSelectedStorageViewRuntime: () => null,
  });
  page2.state.healthTimer = 99;
  page2.paintSmartBays();
  assert.equal(page2.state.healthTimer, null, "idle healthTimer resets to null");
});

function savedViewHarness(fetchImpl, { views = {}, systemId = "s1", enclosureId = "e1", onPaint } = {}) {
  const ctx = load(["readStorageViewSmart", "ensureStorageViewSmartSummary", "readBusySmartLater", "fetchJson"], {
    AbortController, URLSearchParams, encodeURIComponent, document: { hidden: false },
    window: { requestAnimationFrame: (cb) => cb(), setTimeout, clearTimeout },
    STORAGE_VIEW_SMART_READS: 3, SMART_BUSY_PAUSE_MS: 60000,
    paintSmartBays: () => {}, renderSummary: () => {}, renderSearchSummary: () => {},
    scheduleHeatmapTileOverlayRefresh: () => {},
    refreshGridTileAriaLabel: (...args) => onPaint?.(...args),
    slotAccessibleName: () => "", buildStorageViewRuntimeTooltip: () => "",
    getLiveBackedStorageViewSlot: () => null,
    buildSelectionParams: () => new URLSearchParams(`system_id=${ctx.state.selectedSystemId}&enclosure_id=${ctx.state.selectedEnclosureId}`),
    getStorageViewSmartCacheKey: (v, s) => `${ctx.state.selectedSystemId}|${ctx.state.selectedEnclosureId}|${v.id}|${s.slot_index}`,
    getSelectedStorageViewRuntime: () => views[ctx.state.selectedStorageViewRuntimeId] || null,
    fetch: fetchImpl,
  });
  vm.runInContext(fs.readFileSync(path.join(ROOT, "app/static/app_smart_formatters.js"), "utf8"), ctx);
  ctx.state.selectedSystemId = systemId;
  ctx.state.selectedEnclosureId = enclosureId;
  ctx.state.heatmap.enabled = true;
  return { ctx };
}

test("rule 1: refreshing inventory gives a new view object for the same run", async () => {
  const mkView = () => ({ id: "vA", slots: Array.from({ length: 6 }, (_, slot_index) => ({ slot_index, serial: "SANITIZED-A" + slot_index })) });
  const views = { vA: mkView() };
  const pendingReads = [];
  const jsonRes = (body) => ({ ok: true, status: 200, headers: { get: () => null }, json: async () => body });
  const { ctx } = savedViewHarness(async (_url, opts = {}) => {
    if (opts.headers?.["Smart-Pickup"]) return jsonRes({ available: true, temperature_c: 40, health_read_at: 20, health_age_ms: 0 });
    await new Promise((resolve) => pendingReads.push(resolve));
    return jsonRes({ available: true, temperature_c: 30, health_read_at: 10, health_age_ms: 0, refresh_pending: true });
  }, { views });
  ctx.state.selectedStorageViewRuntimeId = "vA";
  const run1 = ctx.readStorageViewSmart(views.vA, [...views.vA.slots]);
  await new Promise(setImmediate);
  pendingReads.shift()();
  for (let i = 0; i < 6; i++) await new Promise(setImmediate);
  assert.equal(pendingReads.length, 3);
  views.vA = mkView(); // new object, same system + shelf + view.id
  const dup = ctx.readStorageViewSmart(views.vA, [...views.vA.slots]);
  await new Promise(setImmediate);
  assert.equal(pendingReads.length, 3, "same view id with new object must stay the same run");
  await dup;
  while (pendingReads.length) { pendingReads.shift()(); for (let i = 0; i < 6; i++) await new Promise(setImmediate); }
  await run1;
});

test("rules 2 & 5: ended run drops waiting follow-ups and view connections stay <= 3 across view change", async () => {
  const mkView = (id, n = 4) => ({ id, slots: Array.from({ length: n }, (_, slot_index) => ({ slot_index, serial: "SANITIZED-" + id + "-" + slot_index })) });
  const views = { vA: mkView("vA", 6), vB: mkView("vB", 4) };
  const pendingReads = [], pendingPickups = [];
  let openView = 0, peakView = 0, pickupsA = 0;
  const jsonRes = (body) => ({ ok: true, status: 200, headers: { get: () => null }, json: async () => body });
  const { ctx } = savedViewHarness(async (url, opts = {}) => {
    const isPickup = Boolean(opts.headers?.["Smart-Pickup"]);
    openView += 1;
    peakView = Math.max(peakView, openView);
    try {
      if (isPickup) {
        if (url.includes("/vA/")) pickupsA += 1;
        await new Promise((resolve) => pendingPickups.push(resolve));
        return jsonRes({ available: true, temperature_c: 40, health_read_at: 20, health_age_ms: 0 });
      }
      await new Promise((resolve) => pendingReads.push(resolve));
      return jsonRes({ available: true, temperature_c: 30, health_read_at: 10, health_age_ms: 0, refresh_pending: true });
    } finally { openView -= 1; }
  }, { views });
  ctx.state.selectedStorageViewRuntimeId = "vA";
  const runA = ctx.readStorageViewSmart(views.vA, [...views.vA.slots]);
  await new Promise(setImmediate);
  pendingReads.shift()();
  for (let i = 0; i < 6; i++) await new Promise(setImmediate);
  ctx.state.selectedStorageViewRuntimeId = "vB";
  const runB = ctx.readStorageViewSmart(views.vB, [...views.vB.slots]);
  for (let i = 0; i < 6; i++) await new Promise(setImmediate);
  while (pendingReads.length) { pendingReads.shift()(); for (let i = 0; i < 6; i++) await new Promise(setImmediate); }
  await Promise.all([runA, runB]);
  for (let i = 0; i < 10; i++) { while (pendingPickups.length) pendingPickups.shift()(); await new Promise(setImmediate); }
  assert.equal(pickupsA, 0, "abandoned vA run must start no follow-ups");
  assert.ok(peakView <= 3, `saved-view connections across view change must stay <= 3 (got ${peakView})`);
});

test("rule 3: dropped follow-up makes its bay due again; failed follow-up keeps the 5-minute rule", async () => {
  const view = { id: "vA", slots: [{ slot_index: 0, serial: "SANITIZED-A0" }, { slot_index: 1, serial: "SANITIZED-A1" }] };
  const views = { vA: view };
  const pendingReads = [];
  let failPickup = false;
  const jsonRes = (body) => ({ ok: true, status: 200, headers: { get: () => null }, json: async () => body });
  const { ctx } = savedViewHarness(async (_url, opts = {}) => {
    if (opts.headers?.["Smart-Pickup"]) {
      if (failPickup) throw new Error("server 500");
      return jsonRes({ available: true, temperature_c: 40, health_read_at: 20, health_age_ms: 0 });
    }
    await new Promise((resolve) => pendingReads.push(resolve));
    return jsonRes({ available: true, temperature_c: 30, health_read_at: 10, health_age_ms: 0, refresh_pending: true });
  }, { views });
  // Dropped follow-up (Heat Map off before reads finish): bay 0 counts as due again.
  ctx.state.selectedStorageViewRuntimeId = "vA";
  const droppedRun = ctx.readStorageViewSmart(view, [...view.slots]);
  await new Promise(setImmediate);
  pendingReads.shift()(); // finish slot 0
  for (let i = 0; i < 6; i++) await new Promise(setImmediate);
  ctx.state.heatmap.enabled = false;
  while (pendingReads.length) { pendingReads.shift()(); for (let i = 0; i < 6; i++) await new Promise(setImmediate); }
  await droppedRun;
  for (let i = 0; i < 6; i++) await new Promise(setImmediate);
  assert.equal(ctx.smartEntryNeedsRead(ctx.state.smartSummaries["s1|e1|vA|0"]), true, "dropped bay must be due again");

  // Failed follow-up: bay keeps today's 5-minute TTL.
  ctx.state.heatmap.enabled = true;
  failPickup = true;
  const failedRun = ctx.readStorageViewSmart(view, [view.slots[0]]);
  await new Promise(setImmediate);
  while (pendingReads.length) { pendingReads.shift()(); for (let i = 0; i < 6; i++) await new Promise(setImmediate); }
  await failedRun;
  for (let i = 0; i < 6; i++) await new Promise(setImmediate);
  assert.equal(ctx.smartEntryNeedsRead(ctx.state.smartSummaries["s1|e1|vA|0"]), false, "failed follow-up keeps today's cache rule");
});

test("rule 4: end of reads is always signalled even when the first read throws", async () => {
  const view = { id: "vErr", slots: [{ slot_index: 0, serial: "SANITIZED-E0" }, { slot_index: 1, serial: "SANITIZED-E1" }] };
  let pickups = 0, threw = false;
  const { ctx } = savedViewHarness(async (_url, opts = {}) => {
    if (opts.headers?.["Smart-Pickup"]) {
      pickups += 1;
      return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ available: true, temperature_c: 41, health_read_at: 20, health_age_ms: 0 }) };
    }
    return { ok: true, status: 200, headers: { get: () => null }, json: async () => ({ available: true, temperature_c: 31, health_read_at: 10, health_age_ms: 0, refresh_pending: true }) };
  }, {
    views: { vErr: view },
    onPaint: (slotIndex) => { if (slotIndex === 0 && !threw) { threw = true; throw new Error("paint failed"); } },
  });
  ctx.state.selectedStorageViewRuntimeId = "vErr";
  await assert.rejects(() => ctx.readStorageViewSmart(view, [...view.slots]), /paint failed/);
  for (let i = 0; i < 6; i++) await new Promise(setImmediate);
  assert.equal(ctx.state.smartViewRun.done, true, "run.done must be set even if slot 0 throws");
  assert.equal(pickups, 1, "readsDone must be signalled so slot 0 follow-up does not hang");
});

test("a dropped pickup asks again for the selected bay only, and never in a hidden tab", async () => {
  for (const [selected, hidden, requests] of [[3, false, 2], [4, false, 1], [3, true, 1]]) {
    let calls = 0;
    const context = load(["ensureSmartSummary"], {
      document: { hidden }, getSelectedLiveSlot: () => ({ slot: selected }),
      sendScopedRequest: async () => {
        calls += 1;
        return { available: true, ...(calls === 1 ? { pickup: Promise.resolve(undefined) } : {}) };
      },
    });
    await context.ensureSmartSummary({ slot: 3 });
    for (let i = 0; i < 5; i += 1) await new Promise(setImmediate);
    assert.equal(calls, requests);
    assert.equal(context.state.smartSummaries["system|enc|3"].requestedAt > 0, requests === 2);
  }
});
