"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/app.js"), "utf8");
const TEMPLATE = fs.readFileSync(path.join(ROOT, "app/templates/index.html"), "utf8");

function functionSource(source, name) {
  let start = source.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `missing function ${name}`);
  if (source.slice(Math.max(0, start - 6), start) === "async ") start -= 6;
  const bodyStart = source.indexOf("{", start);
  let depth = 0;
  for (let index = bodyStart; index < source.length; index += 1) {
    if (source[index] === "{") depth += 1;
    if (source[index] === "}") {
      depth -= 1;
      if (depth === 0) return source.slice(start, index + 1);
    }
  }
  throw new Error(`unterminated function ${name}`);
}

function loadFunctions(names, context = {}) {
  const sandbox = { ...context };
  vm.createContext(sandbox);
  vm.runInContext(`${names.map((name) => functionSource(APP_SOURCE, name)).join("\n")}\nthis.loaded = { ${names.join(", ")} };`, sandbox);
  return sandbox.loaded;
}

function chip() {
  return { className: "status-chip", textContent: "", title: "" };
}

function renderStatusWith(sources) {
  const apiStatusChip = chip();
  const sshStatusChip = chip();
  const historyStatusChip = chip();
  const { renderStatus } = loadFunctions([
    "renderStatus",
    "snapshotSshStatus",
    "apiStatusChipState",
    "sshStatusChipState",
    "platformApiName",
    "currentPlatform",
  ], {
    state: {
      snapshotMode: false,
      snapshot: { sources, last_updated: "2026-09-01T12:00:00Z" },
      history: { configured: false },
    },
    snapshotStatusChip: chip(),
    apiStatusChip,
    sshStatusChip,
    historyStatusChip,
    lastUpdated: { textContent: "", title: "" },
    formatTimestamp: (value) => String(value),
    renderTimezoneLabel() {},
    renderSnapshotBanner() {},
    syncLocation() {},
  });
  renderStatus();
  return { apiStatusChip, sshStatusChip };
}

test("status chips use plain labels and carry the source message as their tooltip", () => {
  const { apiStatusChip, sshStatusChip } = renderStatusWith({
    api: { ok: false, message: "TrueNAS API is unreachable at https://nas.example.test." },
    ssh: { enabled: true, ok: true, message: "SSH probe completed." },
  });
  assert.equal(apiStatusChip.textContent, "TrueNAS API: error");
  assert.equal(apiStatusChip.className, "status-chip error");
  assert.equal(apiStatusChip.title, "TrueNAS API is unreachable at https://nas.example.test.");
  assert.equal(sshStatusChip.textContent, "SSH: OK");
  assert.equal(sshStatusChip.className, "status-chip ok");
  assert.equal(sshStatusChip.title, "SSH probe completed.");
});

test("SSH that was never turned on is shown neutral, not as a degraded state", () => {
  const { apiStatusChip, sshStatusChip } = renderStatusWith({
    api: { ok: true, message: "Connected." },
    ssh: { enabled: false, ok: true, message: "SSH is not configured for this system." },
  });
  assert.equal(apiStatusChip.textContent, "TrueNAS API: OK");
  assert.equal(sshStatusChip.textContent, "SSH: off");
  assert.equal(sshStatusChip.className, "status-chip");
  assert.equal(sshStatusChip.title, "SSH is not configured for this system.");
  assert.doesNotMatch(TEMPLATE, />(API|HIST)<\/div>/);
});

test("cache countdown chips only render when the UI Timing panel is enabled", () => {
  function fakeStrip() {
    const hidden = [];
    return {
      hidden,
      childElementCount: 0,
      innerHTML: "",
      classList: { toggle(name, force) { hidden.push([name, force]); } },
      querySelectorAll() { return []; },
      querySelector() { return null; },
    };
  }
  const definitions = () => [{ key: "snapshot", label: "Snapshot", ttlSeconds: 30, startMs: 0, title: "" }];

  const hiddenStrip = fakeStrip();
  loadFunctions(["renderCacheTimingChips"], {
    cacheTimingChips: hiddenStrip,
    state: { snapshotMode: false, uiPerf: { enabled: false } },
    cacheTimingDefinitions: definitions,
  }).renderCacheTimingChips();
  assert.deepEqual(hiddenStrip.hidden, [["hidden", true]]);
  assert.equal(hiddenStrip.innerHTML, "");

  const shownStrip = fakeStrip();
  loadFunctions(["renderCacheTimingChips"], {
    cacheTimingChips: shownStrip,
    state: { snapshotMode: false, uiPerf: { enabled: true } },
    cacheTimingDefinitions: definitions,
    escapeHtml: (value) => String(value),
    cacheCountdownParts: () => ({ label: "30s", expired: false, progress: 1 }),
    setTextIfChanged() {},
    setBarWidthIfChanged() {},
  }).renderCacheTimingChips();
  assert.deepEqual(shownStrip.hidden, [["hidden", false]]);
  assert.match(shownStrip.innerHTML, /data-cache-timing-key="snapshot"/);
});


test("export estimates disclose bounded and unverified history independently of downsampling", () => {
  const { buildEstimateAdvice } = loadFunctions(["buildEstimateAdvice"]);
  for (const history_coverage of ["truncated", "unknown"]) {
    for (const selected_packaging of ["auto", "html", "zip"]) {
      for (const selected_within_limit of [true, false]) {
        const history_coverage_note = "History is incomplete or unverified.";
        assert.match(buildEstimateAdvice({
          selected_packaging, auto_packaging: "html", selected_within_limit,
          selected_allowed: false, downsampling_label: "None", history_coverage, history_coverage_note,
        }), /History is incomplete or unverified/);
      }
    }
  }
  assert.match(APP_SOURCE, /estimate.history_coverage === "truncated"/);
  assert.match(APP_SOURCE, /state.export.estimate.data\?\.history_coverage_note/);
});

test("header, bay status, and status-line copy avoids developer vocabulary", () => {
  const banned = /enrichment|calibrat|evidence|payload|gmultipath|middleware|sanitized|rollup|first-pass|artifact/i;
  for (const name of [
    "buildViewProfile",
    "mappingHealthSourceNote",
    "summarizeMappingHealth",
    "renderStatus",
    "heatmapMetricContextText",
    "refreshStatusMessage",
    "diskInventorySyncModeSpec",
    "buildEstimateAdvice",
  ]) {
    assert.doesNotMatch(functionSource(APP_SOURCE, name), banned, `${name} still uses developer vocabulary`);
  }
  assert.match(TEMPLATE, /<summary>Summary<\/summary>/);
  assert.match(TEMPLATE, /<h2>Bay assignment<\/h2>/);
  assert.doesNotMatch(TEMPLATE, /Calibration Mapping|Inventory evidence counters|Prefill From Slot|Evidence source and snapshot freshness/);
});

// The shipped age module and renderStatus, on clocks the test moves.
function livePage(serverTime) {
  const clock = { elapsed: 0, skew: 0 };
  const events = {};
  const element = (className = "") => {
    const names = new Set(className.split(" ").filter(Boolean));
    return {
      textContent: "", title: "", dataset: {}, classList: {
        contains: (name) => names.has(name),
        replace(from, to) { names.delete(from); names.add(to); },
        toggle: (name, on) => (on ? names.add(name) : names.delete(name)),
      },
      get className() { return [...names].join(" "); },
      set className(value) { names.clear(); value.split(" ").forEach((name) => names.add(name)); },
    };
  };
  const elements = {
    "inventory-stale-notice": element("status-text hidden"), "status-text": element("status-text"),
    "api-status-chip": element("status-chip"), "ssh-status-chip": element("status-chip"),
  };
  elements["inventory-stale-notice"].dataset.serverTime = serverTime;
  const document = { getElementById: (id) => elements[id], addEventListener(name, run) { events[name] = run; } };
  const page = { clock, document, elements, events, timer: null };
  const sandbox = vm.createContext({
    document, performance: { now: () => clock.elapsed }, clock,
    window: { addEventListener() {}, setTimeout(run, ms) { page.timer = { run, ms }; }, clearTimeout() { page.timer = null; } },
  });
  vm.runInContext("Date.now = () => clock.skew + clock.elapsed", sandbox);
  vm.runInContext(fs.readFileSync(path.join(ROOT, "app/static/app_inventory_age.js"), "utf8"), sandbox);
  page.state = {
    snapshot: { sources: { api: { ok: true }, ssh: { enabled: true, ok: true } }, last_updated: serverTime },
    refreshIntervalSeconds: 300, history: { configured: false },
  };
  page.render = loadFunctions([
    "renderStatus", "apiStatusChipState", "sshStatusChipState", "platformApiName", "currentPlatform",
  ], {
    state: page.state, renderInventoryAge: sandbox.renderInventoryAge, localInventoryTimes: sandbox.localInventoryTimes, snapshotStatusChip: element(), historyStatusChip: element(),
    apiStatusChip: elements["api-status-chip"], sshStatusChip: elements["ssh-status-chip"],
    lastUpdated: {}, formatTimestamp: String, renderTimezoneLabel() {}, renderSnapshotBanner() {}, syncLocation() {},
  }).renderStatus;
  page.nextRefresh = (interval) => sandbox.inventoryRefreshDelay(page.state, interval);
  page.noteServerTime = sandbox.noteServerTime;
  return page;
}

test("a displayed read gets old without another request, keeps a Locate error, and recovers", () => {
  const readAt = Date.parse("2026-01-02T03:04:05Z");
  const page = livePage(new Date(readAt).toISOString());
  const { "inventory-stale-notice": notice, "status-text": action, "api-status-chip": api, "ssh-status-chip": ssh } = page.elements;
  page.render();
  assert.equal(notice.textContent, "");
  assert.equal(api.textContent, "TrueNAS API: OK");

  action.textContent = "Locate failed.";
  page.document.hidden = true;
  page.clock.elapsed = page.timer.ms;
  page.timer.run();
  assert.equal(notice.textContent, "", "a hidden page waits");
  page.document.hidden = false;
  page.events.visibilitychange();
  assert.ok(notice.textContent.includes(new Date(readAt).toLocaleString()));
  assert.equal(notice.dataset.tone, "warning");
  assert.equal(api.textContent, "TrueNAS API: stale");
  assert.equal(ssh.className, "status-chip partial");
  assert.equal(page.nextRefresh(300000), 15000);
  assert.equal(page.nextRefresh(300000), 300000, "one early retry per read");

  page.state.snapshot.last_updated = new Date(readAt + page.clock.elapsed).toISOString();
  page.render();
  assert.equal(notice.textContent, "");
  assert.equal(action.textContent, "Locate failed.");
  assert.equal(ssh.className, "status-chip ok");
});

test("a wrong browser or proxy clock causes no notice and no extra request", async () => {
  for (const [skew, seconds] of [[-180000, 300], [360000, 30], [960000, 300]]) {
    const now = Date.parse("2026-01-02T03:04:05Z");
    const page = livePage(new Date(now).toISOString());
    page.clock.skew = now + skew;
    page.state.refreshIntervalSeconds = seconds;
    page.render();
    const headers = new Map([["Date", new Date(now + 600000).toUTCString()], ["X-Server-Time", new Date(now).toISOString()]]);
    const start = APP_SOURCE.indexOf("  async function fetchJson(");
    await vm.runInNewContext(`(${APP_SOURCE.slice(start, APP_SOURCE.indexOf("\n  }\n", start) + 4).trim()})`, {
      noteServerTime: page.noteServerTime, fetch: async () => ({ ok: true, headers, json: async () => ({}) }),
    })("/api/inventory");
    page.render();
    assert.equal(page.elements["inventory-stale-notice"].textContent, "");
    assert.equal(page.nextRefresh(seconds * 1000), seconds * 1000);
  }
});

test("localInventoryTimes localizes UTC and ISO timestamps with time zone even in offline copies (#2019)", () => {
  const sandbox = vm.createContext({
    document: { getElementById: () => null, addEventListener() {} },
    performance: { now: () => 0 },
    window: { addEventListener() {}, setTimeout() {}, clearTimeout() {} },
  });
  vm.runInContext(fs.readFileSync(path.join(ROOT, "app/static/app_inventory_age.js"), "utf8"), sandbox);
  assert.equal(typeof sandbox.localInventoryTimes, "function");

  const isoNote = "SSH inventory paused after a connection failure. Retry after 2026-12-22T22:45:46.167524+00:00.";
  const utcNote = "SSH inventory paused after a connection failure. Retry after 2026-12-22 22:45:46 UTC.";
  const expected = new Date("2026-12-22T22:45:46Z").toLocaleString(undefined, { timeZoneName: "short" });
  assert.equal(sandbox.localInventoryTimes(isoNote), `SSH inventory paused after a connection failure. Retry after ${expected}.`);
  assert.equal(sandbox.localInventoryTimes(utcNote), `SSH inventory paused after a connection failure. Retry after ${expected}.`);

  const page = livePage("2026-12-22T22:40:00Z");
  page.state.snapshot.sources.ssh = { enabled: true, ok: false, required_ok: false, message: isoNote };
  page.render();
  assert.equal(page.elements["ssh-status-chip"].title, `SSH inventory paused after a connection failure. Retry after ${expected}.`);
});

test("storage view refresh error status joins sentences with a single full stop (#2019)", async () => {
  const statuses = [];
  const state = {
    snapshotMode: false,
    selectedSystemId: "sys-1",
    selectedStorageViewRuntimeId: "",
    storageViewsRuntimeRequestToken: 0,
    storageViewsRuntimeLoading: false,
    storageViewsRuntimeError: null,
    storageViewsOutdated: false,
    pendingDefaultSelection: false,
  };
  const { fetchStorageViewRuntime } = loadFunctions(["fetchStorageViewRuntime"], {
    Promise,
    String,
    URLSearchParams,
    state,
    currentUiScopeKey: () => "sys-1::enc-1",
    buildSelectionParams: () => new URLSearchParams(),
    retryBusyRead: (fn) => fn(),
    busyReadRetryMessage: () => "",
    statusText: { dataset: { tone: "info" } },
    setStatus: (text, tone) => statuses.push({ text, tone }),
    renderStorageViewRuntimeStatus() {},
    renderSelectors() {},
    renderAll() {},
    fetchJson: async () => { throw new Error("Temporary outage. Try again in a moment."); },
    ensureHeatmapData() {},
    ensureHeatmapSmart() {},
  });

  await fetchStorageViewRuntime(false, false);
  assert.equal(statuses.length, 1);
  assert.equal(statuses[0].text, "Storage view refresh failed: Temporary outage. Try again in a moment. Retry storage views.");
  assert.doesNotMatch(statuses[0].text, /\.\./);
});
