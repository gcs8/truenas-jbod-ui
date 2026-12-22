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
  const start = source.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `missing function ${name}`);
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

test("a displayed read ages without another request and recovers without clearing a Locate error", () => {
  const events = {};
  const clock = { now: 0 };
  let timer;
  const banner = { textContent: "", classList: { toggle() {} } };
  const document = { getElementById: () => banner, addEventListener: (name, fn) => { events[name] = fn; } };
  const window = {
    addEventListener: document.addEventListener,
    setTimeout(fn, ms) { timer = { fn, ms }; }, clearTimeout() { timer = null; },
  };
  const sandbox = vm.createContext({ document, window, clock });
  vm.runInContext("Date.now = () => clock.now", sandbox);
  vm.runInContext(fs.readFileSync(path.join(ROOT, "app/static/app_inventory_age.js"), "utf8"), sandbox);
  const apiStatusChip = chip();
  const state = {
    snapshot: { sources: { api: { ok: true } }, last_updated: new Date(0).toISOString() },
    refreshIntervalSeconds: 300, history: { configured: false },
  };
  const { renderStatus } = loadFunctions([
    "renderStatus", "apiStatusChipState", "sshStatusChipState", "platformApiName", "currentPlatform",
  ], {
    state, renderInventoryAge: sandbox.renderInventoryAge, apiStatusChip, snapshotStatusChip: chip(),
    sshStatusChip: chip(), historyStatusChip: chip(), lastUpdated: {}, formatTimestamp: String,
    setStatus() { assert.fail("must not overwrite an action result"); },
    renderTimezoneLabel() {}, renderSnapshotBanner() {}, syncLocation() {},
  });
  renderStatus();
  assert.ok(timer.ms > 330000);
  clock.now = timer.ms;
  timer.fn();
  assert.ok(banner.textContent);
  assert.doesNotMatch(apiStatusChip.className, /\bok\b/);
  state.snapshot.last_updated = new Date(clock.now).toISOString();
  renderStatus();
  assert.equal(banner.textContent, "");
  document.hidden = true;
  clock.now += timer.ms;
  timer.fn();
  document.hidden = false;
  events.visibilitychange();
  assert.ok(banner.textContent);
  assert.doesNotMatch(apiStatusChip.className, /\bok\b/);
});
