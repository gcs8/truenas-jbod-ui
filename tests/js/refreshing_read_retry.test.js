"use strict";

// #1144: while the app's own background inventory refresh runs, a read with no
// cached view to fall back on answers a retryable 503 ("The inventory is still
// refreshing", with Retry-After). The page's read callers retry it a bounded
// number of times with the wait shown, instead of ending in "Live estimate
// unavailable" or a failed load. Forced refreshes, writes and identify lights
// are never retried.

const assert = require("node:assert/strict");
const test = require("node:test");
const vm = require("node:vm");

const APP_SOURCE = require("./helpers/main_page_source").mainPageSource();

function functionSource(name) {
  const patterns = [`async function ${name}(`, `function ${name}(`];
  const start = patterns.reduce((found, pattern) => {
    const index = APP_SOURCE.indexOf(pattern);
    return found === -1 || (index !== -1 && index < found) ? index : found;
  }, -1);
  assert.notEqual(start, -1, `function ${name} must exist`);
  const parametersEnd = APP_SOURCE.indexOf(")", start);
  const bodyStart = APP_SOURCE.indexOf("{", parametersEnd);
  let depth = 0;
  let quote = null;
  let lineComment = false;
  for (let index = bodyStart; index < APP_SOURCE.length; index += 1) {
    const character = APP_SOURCE[index];
    const next = APP_SOURCE[index + 1];
    if (lineComment) {
      lineComment = character !== "\n";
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

const RETRY_HELPERS = ["busyReadRetryDelayMs", "busyReadRetryMessage", "snapshotExportRetryDelayMs", "retryBusyRead", "smartSummaryRequestSignal", "isSmartSummaryTimeout", "smartSummaryFailureMessage"];

function constantValue(name) {
  const match = APP_SOURCE.match(new RegExp(`const ${name} = (\\d+);`));
  assert.ok(match, `constant ${name} must exist`);
  return Number(match[1]);
}

function load(names, context = {}) {
  const waits = [];
  const sandbox = vm.createContext({
    Math,
    Number,
    Boolean,
    Symbol,
    URLSearchParams,
    BUSY_READ_RETRY_LIMIT: constantValue("BUSY_READ_RETRY_LIMIT"),
    BUSY_READ_RETRY_MAX_DELAY_MS: constantValue("BUSY_READ_RETRY_MAX_DELAY_MS"),
    // Waits resolve at once; the delays asked for are recorded.
    waitMs: async (delayMs) => { waits.push(delayMs); },
    state: {},
    // #1161: SMART summary reads carry a native deadline.
    AbortSignal,
    SMART_SUMMARY_REQUEST_TIMEOUT_MS: constantValue("SMART_SUMMARY_REQUEST_TIMEOUT_MS"),
    SMART_BATCH_REQUEST_TIMEOUT_MS: constantValue("SMART_BATCH_REQUEST_TIMEOUT_MS"),
    ...context,
  });
  require("./helpers/page_request")(sandbox);
  vm.runInContext(`${["readStatus", ...RETRY_HELPERS, ...names].map(functionSource).join("\n")}
this.__loaded = { ${[...RETRY_HELPERS, ...names].join(", ")} };`, sandbox);
  return { ...sandbox.__loaded, waits, sandbox };
}

function busy(retryAfterSeconds = 2) {
  const error = new Error("The inventory is still refreshing. Try again in a moment.");
  error.status = 503;
  error.retryAfterSeconds = retryAfterSeconds;
  return error;
}

function httpResponse(status, payload, retryAfter = null) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: (name) => (name.toLowerCase() === "retry-after" ? retryAfter : null) },
    json: async () => payload,
  };
}

test("a retryable 503 is retried after its Retry-After, a bounded number of times", async () => {
  const limit = constantValue("BUSY_READ_RETRY_LIMIT");
  const { retryBusyRead, waits } = load([]);
  let reads = 0;
  const retries = [];
  await assert.rejects(
    retryBusyRead(async () => { reads += 1; throw busy(2); }, { onRetry: (attempt) => retries.push(attempt) }),
    /still refreshing/,
  );
  assert.equal(reads, limit + 1);
  assert.deepEqual(retries, Array.from({ length: limit }, (_, index) => index + 1));
  assert.deepEqual(waits, Array.from({ length: limit }, () => 2000));

  reads = 0;
  const value = await retryBusyRead(async () => {
    reads += 1;
    if (reads < 3) throw busy(1);
    return "loaded";
  });
  assert.equal(value, "loaded");
  assert.equal(reads, 3);
});

test("only a 503 with Retry-After is retried, and the wait is clamped", async () => {
  const { retryBusyRead, busyReadRetryDelayMs } = load([]);
  for (const error of [
    Object.assign(new Error("server fault"), { status: 500, retryAfterSeconds: 2 }),
    Object.assign(new Error("unavailable"), { status: 503, retryAfterSeconds: null }),
    Object.assign(new Error("conflict"), { status: 409 }),
    new Error("Failed to fetch"),
  ]) {
    let reads = 0;
    await assert.rejects(retryBusyRead(async () => { reads += 1; throw error; }));
    assert.equal(reads, 1, error.message);
  }
  assert.equal(busyReadRetryDelayMs(busy(0)), 1000);
  assert.equal(busyReadRetryDelayMs(busy(600)), constantValue("BUSY_READ_RETRY_MAX_DELAY_MS"));
});

test("a superseded read stops retrying", async () => {
  const { retryBusyRead } = load([]);
  let current = true;
  let reads = 0;
  await assert.rejects(retryBusyRead(async () => {
    reads += 1;
    current = false;
    throw busy();
  }, { isCurrent: () => current }));
  assert.equal(reads, 1);
});

function exportEstimateState() {
  return {
    snapshotMode: false,
    export: { estimate: { loading: false, error: null, data: null, retryNote: null, requestToken: 0 } },
  };
}

function loadEstimate(state, fetch, dialog = { open: true }) {
  const shown = [];
  const loaded = load(["refreshSnapshotExportEstimate"], {
    state,
    fetch,
    exportSnapshotDialog: dialog,
    buildScopedUrl: (url) => url,
    snapshotExportRequestPayload: () => ({}),
    snapshotExportEstimateBasisKey: () => "basis",
    updateSnapshotExportEstimateSelectionFromCache: () => false,
    syncSnapshotExportDialog: () => shown.push({
      loading: state.export.estimate.loading,
      retryNote: state.export.estimate.retryNote,
      error: state.export.estimate.error,
    }),
    retryAfterSecondsFrom: (response) => {
      const value = response.headers.get("Retry-After");
      return value === null ? null : Number(value);
    },
  });
  return { ...loaded, shown };
}

test("the export estimate retries 'still refreshing' with the wait shown, then shows the estimate", async () => {
  const state = exportEstimateState();
  const responses = [
    httpResponse(503, { detail: "The inventory is still refreshing. Try again in a moment." }, "2"),
    httpResponse(200, { html_size_label: "2.0 MiB", inventory_note: "The inventory refresh is taking longer than usual." }),
  ];
  let requests = 0;
  const { refreshSnapshotExportEstimate, shown, waits } = loadEstimate(state, async () => responses[requests++]);

  await refreshSnapshotExportEstimate();

  assert.equal(requests, 2);
  assert.deepEqual(waits, [2000]);
  // While it waited, the dialog said why and when it would try again.
  const waiting = shown.find((entry) => entry.loading && entry.retryNote);
  assert.ok(waiting, JSON.stringify(shown));
  assert.match(waiting.retryNote, /still refreshing.*again in 2 s.*retry 1 of 3/);
  assert.equal(state.export.estimate.error, null);
  assert.equal(state.export.estimate.data.html_size_label, "2.0 MiB");
  assert.equal(state.export.estimate.retryNote, null);
  assert.equal(state.export.estimate.loading, false);
});

test("the export estimate pauses after its bounded retries and offers a neutral retry", async () => {
  const state = exportEstimateState();
  let requests = 0;
  const { refreshSnapshotExportEstimate } = loadEstimate(state, async () => {
    requests += 1;
    return httpResponse(503, { detail: "The inventory is still refreshing. Try again in a moment." }, "2");
  });

  await refreshSnapshotExportEstimate();

  assert.equal(requests, constantValue("BUSY_READ_RETRY_LIMIT") + 1);
  assert.equal(state.export.estimate.data, null);
  assert.equal(state.export.estimate.error, null);
  assert.match(state.export.estimate.retryNote, /still refreshing/);
  assert.ok(state.export.estimate.retryAtMs > Date.now());
  assert.equal(state.export.estimate.loading, false);
});

test("the export estimate does not retry an error that waiting will not clear", async () => {
  const state = exportEstimateState();
  let requests = 0;
  const { refreshSnapshotExportEstimate } = loadEstimate(state, async () => {
    requests += 1;
    return httpResponse(500, { detail: "synthetic fault" });
  });
  await refreshSnapshotExportEstimate();
  assert.equal(requests, 1);
  assert.match(state.export.estimate.error, /synthetic fault/);
});

test("a failed inventory refresh without Retry-After shows its reason once", async () => {
  const state = exportEstimateState();
  let requests = 0;
  const { refreshSnapshotExportEstimate } = loadEstimate(state, async () => {
    requests += 1;
    return httpResponse(503, { detail: "The inventory refresh did not provide the data needed for this estimate." });
  });
  await refreshSnapshotExportEstimate();
  assert.equal(requests, 1);
  assert.match(state.export.estimate.error, /inventory refresh did not provide/);
  assert.ok(!state.export.estimate.retryNote);
});

test("closing the export dialog stops the estimate's retries", async () => {
  const state = exportEstimateState();
  const dialog = { open: true };
  let requests = 0;
  const { refreshSnapshotExportEstimate } = loadEstimate(state, async () => {
    requests += 1;
    dialog.open = false;
    return httpResponse(503, { detail: "The inventory is still refreshing. Try again in a moment." }, "2");
  }, dialog);
  await refreshSnapshotExportEstimate();
  assert.equal(requests, 1);
});

test("the estimate shows the note when it was made from an older cached view", () => {
  const element = { innerHTML: "" };
  const state = exportEstimateState();
  state.export.estimate.data = {
    html_size_label: "2.0 MiB",
    zip_size_label: "1.0 MiB",
    html_within_limit: true,
    zip_within_limit: true,
    selected_within_limit: true,
    selected_allowed: true,
    selected_packaging: "auto",
    auto_packaging: "html",
    inventory_note: "The inventory refresh is taking longer than usual, so this view shows the inventory read at <then>.",
  };
  const { renderSnapshotExportEstimate } = load([
    "escapeHtml",
    "estimatePackagingLabel",
    "estimateCurrentPackagingLabel",
    "estimateCurrentPackagingMeta",
    "buildEstimateAdvice",
    "renderSnapshotExportEstimate",
  ], { state, exportSnapshotEstimate: element, String, formatTimestamp: () => "local read time" });
  renderSnapshotExportEstimate();
  assert.match(element.innerHTML, /taking longer than usual, so this view shows the inventory read at &lt;then&gt;\./);

  const estimate = state.export.estimate.data;
  estimate.inventory_read_at = "2026-01-02T03:04:05.123456+00:00";
  for (const partial of [false, true]) {
    estimate.partial = partial;
    estimate.inventory_note = "Could not reach <source>.";
    renderSnapshotExportEstimate();
    assert.equal(element.innerHTML.split("Could not reach &lt;source&gt;.").length - 1, 1);
    assert.equal(element.innerHTML.split("local read time").length - 1, 1);

    // The reader's delay note already dates the retained inventory to the second.
    estimate.inventory_note = "Refresh delayed; showing inventory read at 2026-01-02 03:04:05 UTC.";
    renderSnapshotExportEstimate();
    assert.match(element.innerHTML, /Refresh delayed; showing inventory read at/);
    assert.equal((element.innerHTML.match(/local read time|2026-01-02 03:04:05 UTC/g) || []).length, 1);
  }
});

test("partial sizes name omitted inputs and leave the final size check to download", () => {
  const h = exportDialogHarness([]);
  h.state.export.estimate.data = { partial: true, unread_smart_bays: 3, history_omitted: false,
    history_coverage_note: "Bounded history included.", size_limit_label: "900 KiB", selected_within_limit: false,
    html_size_label: "2 MiB", zip_size_label: "1 MiB", selected_allowed: false };
  h.syncSnapshotExportDialog();
  assert.match(h.estimateElement.innerHTML, /Partial estimate.*2 MiB.*1 MiB/s);
  assert.match(h.estimateElement.innerHTML, /SMART.*3 bays/);
  assert.match(h.estimateElement.innerHTML, /over.*900 KiB/i);
  assert.match(h.estimateElement.innerHTML, /allow.*larger/i);
  assert.match(h.sandbox.exportSnapshotNote.textContent, /Bounded history included/);
  assert.doesNotMatch(h.sandbox.exportSnapshotNote.textContent, /will be omitted/);
  assert.doesNotMatch(h.estimateElement.innerHTML, /Will save|History omitted/);
  assert.equal(h.confirm.disabled, false);
  Object.assign(h.state.export.estimate.data, { allow_oversize: true, selected_allowed: true });
  h.syncSnapshotExportDialog();
  assert.match(h.estimateElement.innerHTML, /over.*900 KiB/i);
  assert.doesNotMatch(h.estimateElement.innerHTML, /or allow a larger file/i);
});

test("omitted history never appears beside a coverage or thinning claim", () => {
  const h = exportDialogHarness([]);
  for (const partial of [false, true]) {
    h.state.export.estimate.data = { partial, unread_smart_bays: 1, history_omitted: true,
      selected_packaging: "auto", auto_packaging: "html", selected_allowed: true,
      history_coverage: "unknown", history_coverage_note: "History coverage is unverified.",
      downsampling_label: "Hourly", downsampling_note: "History will be thinned." };
    h.syncSnapshotExportDialog();
    const dialog = `${h.sandbox.exportSnapshotNote.textContent} ${h.estimateElement.innerHTML}`;
    assert.match(dialog, /omitted/i);
    assert.doesNotMatch(dialog, /unverified|thinned/i);
  }
});

function exportDialogHarness(responses) {
  const state = exportEstimateState();
  state.snapshot = {};
  Object.assign(state.export, { running: false, packaging: "zip", redactSensitive: true });
  const clock = { now: 100_000 };
  const requests = [], statuses = [], downloads = [];
  const estimateElement = { innerHTML: "" };
  const confirm = { disabled: false, textContent: "Download copy", addEventListener(_event, handler) { this.click = handler; } };
  const retryEstimate = { ...confirm, classList: { toggle(_name, hidden) { retryEstimate.hidden = hidden; } } };
  const dialog = { open: true, close() { this.open = false; } };
  const h = load([
    "refreshSnapshotExportEstimate", "exportEnclosureSnapshot", "syncSnapshotExportDialog",
    "renderSnapshotExportEstimate", "escapeHtml", "closeSnapshotExportDialog",
    "estimatePackagingLabel", "estimateCurrentPackagingLabel", "estimateCurrentPackagingMeta", "buildEstimateAdvice",
  ], {
    state, AbortController, Date: { now: () => clock.now },
    exportSnapshotDialog: dialog, exportSnapshotConfirm: confirm, exportEstimateRetry: retryEstimate,
    exportSnapshotEstimate: estimateElement, exportSnapshotNote: { textContent: "" },
    exportSnapshotWindowHint: null, exportRedactToggle: null, exportPackagingSelect: null,
    exportAllowOversizeToggle: null,
    renderSnapshotExportScopeControls() {}, getSelectedEnclosureOption: () => ({ label: "Synthetic shelf" }),
    selectedExportEnclosureIds: () => ["enclosure-a"], selectedExportStorageViewIds: () => [],
    currentHistoryWindowHours: () => 24, formatHistoryWindowDescription: () => "24 hours",
    snapshotExportSelectionDescription: () => "No bay selected.", isHistoryAvailable: () => false,
    buildScopedUrl: url => url, currentUiScopeKey: () => "scope",
    snapshotExportRequestPayload: () => ({ packaging: state.export.packaging, redact_sensitive: state.export.redactSensitive }),
    snapshotExportEstimateBasisKey: () => state.export.packaging,
    updateSnapshotExportEstimateSelectionFromCache: () => false,
    retryAfterSecondsFrom: response => response.headers.get("Retry-After") === null ? null : Number(response.headers.get("Retry-After")),
    fetch: async (url, options) => {
      requests.push({ url, options });
      assert.ok(responses.length, "only an explicit retry may send another request");
      return responses.shift();
    },
    setStatus: (text, kind = "info") => statuses.push({ text, kind }),
    window: { URL: { createObjectURL: () => "blob:synthetic", revokeObjectURL() {} } },
    document: { body: { appendChild() {} }, createElement: () => ({ click() { downloads.push(this.download); }, remove() {} }) },
    resolveDownloadFilename: () => "snapshot.zip", formatScopeLabel: () => "synthetic",
    formatArtifactSize: () => "1 MiB",
  });
  const start = APP_SOURCE.indexOf("  if (exportSnapshotConfirm) {", APP_SOURCE.indexOf('exportSnapshotCancel.addEventListener'));
  const end = APP_SOURCE.indexOf("  if (exportRedactToggle)", start);
  vm.runInContext(APP_SOURCE.slice(start, end), h.sandbox);
  return { ...h, state, clock, requests, statuses, downloads, confirm, retryEstimate, dialog, estimateElement };
}

test("the estimate retry action keeps the dialog settings and waits the full Retry-After", async () => {
  const h = exportDialogHarness(Array.from({ length: 4 }, () => httpResponse(503, { detail: "Still refreshing." }, "12")));
  await h.refreshSnapshotExportEstimate();
  assert.equal(h.confirm.textContent, "Download copy");
  assert.equal(h.retryEstimate.hidden, false);
  assert.equal(h.confirm.disabled, false);
  assert.doesNotMatch(h.estimateElement.innerHTML, /unavailable|warning|error/i);
  assert.match(h.estimateElement.innerHTML, /still refreshing/i);
  assert.deepEqual(h.waits, Array(3).fill(constantValue("BUSY_READ_RETRY_MAX_DELAY_MS")));
  assert.equal(h.requests.length, 4);
  // A manual retry is another estimate, never a download or a reopened dialog.
  let release;
  h.sandbox.waitMs = delay => new Promise(resolve => { h.waits.push(delay); release = resolve; });
  h.retryEstimate.click();
  assert.equal(h.retryEstimate.disabled, true);
  assert.equal(h.confirm.disabled, false);
  assert.equal(h.waits.at(-1), 12000);
  assert.equal(h.requests.length, 4, "the manual retry must wait for Retry-After");
  h.dialog.open = false;
  release();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.requests.length, 4, "closing the dialog cancels a waiting manual retry");
  assert.equal(h.state.export.packaging, "zip");
  assert.equal(h.state.export.redactSensitive, true);
  assert.equal(h.downloads.length, 0);
});

test("Download copy works during an automatic estimate retry", async () => {
  const h = exportDialogHarness([httpResponse(503, {}, "60"), { ...httpResponse(200, {}), blob: async () => ({}) }]);
  let release;
  h.sandbox.waitMs = delay => new Promise(resolve => { h.waits.push(delay); release = resolve; });
  const estimating = h.refreshSnapshotExportEstimate();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.waits[0], constantValue("BUSY_READ_RETRY_MAX_DELAY_MS"));
  assert.equal(h.confirm.disabled, false);
  h.confirm.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.requests[1].url, "/api/export/enclosure-snapshot");
  assert.deepEqual(h.downloads, ["snapshot.zip"]);
  release();
  await estimating;
  assert.equal(h.requests.length, 2);
});

test("Download copy uses the export route when estimate retries have paused", async () => {
  const h = exportDialogHarness([
    ...Array.from({ length: 4 }, () => httpResponse(503, {}, "2")),
    { ...httpResponse(200, {}), blob: async () => ({}) },
  ]);
  await h.refreshSnapshotExportEstimate();
  assert.equal(h.retryEstimate.hidden, false);
  h.sandbox.waitMs = () => new Promise(() => {}); // Keep a misrouted estimate at its retry deadline.
  h.confirm.click();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.requests.at(-1).url, "/api/export/enclosure-snapshot");
  assert.deepEqual(h.downloads, ["snapshot.zip"]);
});

test("an explicit estimate retry succeeds without restarting the export", async () => {
  const h = exportDialogHarness(Array.from({ length: 4 }, () => httpResponse(503, { detail: "Still refreshing." }, "2")));
  await h.refreshSnapshotExportEstimate();
  h.sandbox.renderSnapshotExportEstimate = () => {};
  h.sandbox.fetch = async (url, options) => {
    h.requests.push({ url, options });
    return httpResponse(200, { selected_allowed: true, html_size_label: "1 MiB" });
  };
  await h.refreshSnapshotExportEstimate();
  assert.equal(h.requests.length, 5);
  assert.ok(h.requests.every(request => request.url.endsWith("/estimate")));
  assert.ok(h.requests.every(request => request.options.body === h.requests[0].options.body));
  assert.equal(h.state.export.estimate.error, null);
  assert.equal(h.state.export.estimate.data.html_size_label, "1 MiB");
  assert.equal(h.state.export.estimate.retryNote, null);
  assert.equal(h.confirm.textContent, "Download copy");
  assert.equal(h.dialog.open, true);
  assert.equal(h.downloads.length, 0);
  assert.deepEqual(h.waits, [2000, 2000, 2000, 2000]);
});

test("a busy download offers a neutral retry and preserves the selected export", async () => {
  const success = { ...httpResponse(200, {}), blob: async () => ({}) };
  const h = exportDialogHarness([httpResponse(503, { detail: "Still refreshing." }, "12"), success]);
  await h.exportEnclosureSnapshot();
  assert.equal(h.requests.length, 1, "a busy download waits for the operator's retry");
  assert.equal(h.state.export.running, false);
  assert.equal(h.dialog.open, true);
  assert.equal(h.confirm.textContent, "Retry download");
  assert.equal(h.confirm.disabled, false);
  assert.ok(h.statuses.every(row => row.kind === "info"));
  assert.match(h.statuses.at(-1).text, /still refreshing/i);
  let release;
  h.sandbox.waitMs = delay => new Promise(resolve => { h.waits.push(delay); release = resolve; });
  h.confirm.click();
  assert.equal(h.state.export.running, true);
  assert.equal(h.confirm.disabled, true);
  assert.deepEqual(h.waits, [12000]);
  assert.equal(h.requests.length, 1, "Retry-After is respected before re-asking");
  release();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.requests.length, 2);
  assert.equal(h.requests[0].options.body, h.requests[1].options.body);
  assert.deepEqual(h.downloads, ["snapshot.zip"]);
  assert.equal(h.dialog.open, false);
  assert.equal(h.confirm.textContent, "Download copy");
});

test("closing the dialog during a busy download retry does not send another request", async () => {
  const h = exportDialogHarness([httpResponse(503, { detail: "Still refreshing." }, "2")]);
  await h.exportEnclosureSnapshot();
  let release;
  h.sandbox.waitMs = () => new Promise(resolve => { release = resolve; });
  const retry = h.exportEnclosureSnapshot();
  assert.equal(h.requests.length, 1);
  h.dialog.open = false;
  release();
  await retry;
  assert.equal(h.requests.length, 1);
  assert.equal(h.state.export.running, false);
  assert.equal(h.downloads.length, 0);
});

test("reopening the dialog cannot revive a cancelled download retry", async () => {
  let finish;
  const h = exportDialogHarness([httpResponse(503, {}, "2"), new Promise(resolve => { finish = resolve; })]);
  await h.exportEnclosureSnapshot();
  let release;
  h.sandbox.waitMs = () => new Promise(resolve => { release = resolve; });
  const retry = h.exportEnclosureSnapshot();
  assert.match(h.statuses.at(-1).text, /Trying the download again/);
  h.closeSnapshotExportDialog();
  assert.match(h.statuses.at(-1).text, /retry cancelled/i);
  h.dialog.open = true;
  h.syncSnapshotExportDialog();
  assert.equal(h.confirm.textContent, "Download copy");
  assert.equal(h.confirm.disabled, false);
  const next = h.exportEnclosureSnapshot();
  release();
  await retry;
  assert.equal(h.requests.length, 2, "only the new dialog can start another request");
  assert.equal(h.dialog.open, true);
  assert.equal(h.state.export.running, true, "the cancelled wait must not unlock the new download");
  assert.equal(h.confirm.disabled, true);
  finish({ ...httpResponse(200, {}), blob: async () => ({}) });
  await next;
  assert.deepEqual(h.downloads, ["snapshot.zip"]);
});

test("an offline copy can outlast a refresh but a stalled body releases the dialog", async () => {
  const h = exportDialogHarness([{ ...httpResponse(200, {}), blob: () => new Promise(() => {}) }]);
  let tick;
  h.sandbox.setInterval = fn => { tick = fn; return 1; };
  h.sandbox.clearInterval = () => { tick = null; };
  const download = h.exportEnclosureSnapshot();
  await new Promise(resolve => setImmediate(resolve));
  for (let i = 0; i < 3599; i++) tick();
  assert.equal(h.requests[0].options.signal.aborted, false);
  tick();
  await download;
  assert.equal(h.requests[0].options.signal.aborted, true);
  assert.equal(h.state.export.running, false);
  assert.equal(h.requests.length, 1);
  assert.equal(h.downloads.length, 0);
  assert.equal(tick, null);
});

test("closing aborts the download and keeps it locked until the body settles", async () => {
  let finishBody;
  const h = exportDialogHarness([{ ...httpResponse(200, {}), blob: () => new Promise(resolve => { finishBody = resolve; }) }]);
  const download = h.exportEnclosureSnapshot();
  await new Promise(resolve => setImmediate(resolve));
  const signal = h.requests[0].options.signal;
  h.closeSnapshotExportDialog();
  assert.equal(signal?.aborted, true, "Cancel must abort the export POST");
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(h.statuses.at(-1).text, "Download cancelled.");
  h.dialog.open = true;
  h.syncSnapshotExportDialog();
  assert.equal(h.confirm.disabled, true);
  await h.exportEnclosureSnapshot();
  assert.equal(h.requests.length, 1, "no second POST before the cancelled one settles");
  finishBody({}); // A late success despite abort must not deliver a file or close the new dialog.
  await download;
  assert.deepEqual(h.downloads, []);
  assert.equal(h.dialog.open, true);
  assert.equal(h.confirm.disabled, false);
  assert.equal(h.statuses.at(-1).text, "Download cancelled.");
});

test("an offered download retry is cleared when another system opens its dialog", async () => {
  const h = exportDialogHarness([httpResponse(503, {}, "5")]);
  await h.exportEnclosureSnapshot();
  assert.equal(h.confirm.textContent, "Retry download");
  h.closeSnapshotExportDialog();
  h.sandbox.currentUiScopeKey = () => "second-system";
  h.dialog.open = true;
  h.syncSnapshotExportDialog();
  assert.equal(h.confirm.textContent, "Download copy");
  assert.equal(h.confirm.disabled, false);
  assert.equal(h.requests.length, 1);
});

test("a late busy response cannot offer a retry in another system's dialog", async () => {
  const h = exportDialogHarness([]);
  let respond;
  h.sandbox.fetch = () => new Promise(resolve => { respond = resolve; });
  const download = h.exportEnclosureSnapshot();
  h.closeSnapshotExportDialog();
  h.sandbox.currentUiScopeKey = () => "second-system";
  h.dialog.open = true;
  respond(httpResponse(503, {}, "5"));
  await download;
  assert.equal(h.confirm.textContent, "Download copy");
  assert.doesNotMatch(h.sandbox.exportSnapshotNote.textContent, /retry the download/i);
});

test("a waiting download retry cannot follow a different scope or changed settings", async () => {
  for (const change of ["scope", "settings"]) {
    const h = exportDialogHarness([httpResponse(503, { detail: "Still refreshing." }, "2")]);
    await h.exportEnclosureSnapshot();
    let release;
    h.sandbox.waitMs = () => new Promise(resolve => { release = resolve; });
    const retry = h.exportEnclosureSnapshot();
    if (change === "scope") h.sandbox.currentUiScopeKey = () => "another-scope";
    else h.state.export.packaging = "html";
    release();
    await retry;
    assert.equal(h.requests.length, 1, change);
    assert.match(h.statuses.at(-1).text, /retry cancelled/i);
    assert.equal(h.state.export.running, false);
    assert.equal(h.downloads.length, 0);
  }
});

test("a non-busy download error remains an error without a retry label", async () => {
  const h = exportDialogHarness([httpResponse(500, { detail: "Synthetic fault." })]);
  await h.exportEnclosureSnapshot();
  assert.equal(h.requests.length, 1);
  assert.equal(h.confirm.textContent, "Download copy");
  assert.equal(h.statuses.at(-1).kind, "error");
  assert.match(h.statuses.at(-1).text, /Synthetic fault/);
  assert.equal(h.waits.length, 0);
});

function refreshContext(state, fetchJson, statuses) {
  return {
    state,
    fetchJson,
    cancelAutoRefreshTimer() {},
    beginUiPerfRun() { return null; },
    refreshStatusMessage: () => "Loading...",
    setStatus(message) { statuses.push(message); },
    buildSelectionParams() { return new URLSearchParams(); },
    applySnapshot(snapshot) { state.applied = snapshot; },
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
    renderStorageViewRuntimeStatus() {},
    scheduleAutoRefresh() {},
  };
}

function refreshState() {
  return {
    snapshotMode: false,
    mappingFormDirty: false,
    latestRefreshToken: 0,
    refreshesInFlight: 0,
    selectedSystemId: "system-a",
    selectedEnclosureId: "enclosure-b",
    storageViewsRuntimeLoading: false,
    sasFabric: { open: false },
    history: { configured: false },
    uiPerf: { currentRun: null },
  };
}

test("an enclosure switch answered 'still refreshing' is retried with the wait shown", async () => {
  const state = refreshState();
  const statuses = [];
  const urls = [];
  const { refreshSnapshot } = load(["refreshSnapshot"], refreshContext(state, async (url) => {
    urls.push(url);
    if (urls.length === 1) throw busy(2);
    return { selected_system_id: "system-a", selected_enclosure_id: "enclosure-b", slots: [] };
  }, statuses));

  await refreshSnapshot(false, "enclosure-switch");

  assert.equal(urls.length, 2);
  assert.ok(urls.every((url) => url.includes("force=false")));
  assert.equal(state.applied.selected_enclosure_id, "enclosure-b");
  assert.ok(statuses.some((message) => /^Loading\.\.\. The inventory is still refreshing\. Trying again in 2 s/.test(message)), statuses);
  assert.equal(statuses.at(-1), "Up to date.");
});

test("a light always gets its own 120 ticks behind queued reads", async () => {
  const active = [], controller = new AbortController();
  let tick;
  const { fetchJson } = load(["fetchJson"], {
    readUiAuthenticatedHeaders: () => ({}), setInterval(fn) { tick = fn; }, clearInterval() { tick = null; },
    fetch: (_, { signal }) => new Promise(() => active.push(signal)),
  });
  const reads = Promise.allSettled(Array.from({ length: 8 }, () => fetchJson("/api/inventory", { signal: controller.signal })));
  const light = fetchJson("/api/slots/0/led?system_id=a", { method: "POST", readUiAuth: true });
  for (let i = 0; i < 119; i++) tick();
  assert.equal(active.at(-1).aborted, false);
  tick();
  assert.equal(active.at(-1).aborted, true);
  await assert.rejects(light, e => e.unknown);
  assert.ok(active.slice(0, -1).every(signal => !signal.aborted));
  const options = { method: "POST", readUiAuth: true, signal: controller.signal };
  const sent = fetchJson("/api/slots/1/led", options);
  controller.abort();
  await assert.rejects(sent, e => e.unknown);
  assert.ok((await reads).every(r => r.reason.name === "AbortError"));
  await assert.rejects(fetchJson("/api/slots/2/led", options), { name: "AbortError" });
  assert.equal(active.length, 10, "pre-cancelled change never dispatched");
  assert.equal(tick, null);
});

test("the queue gets fresh read budgets and a wake-up is only one tick", async () => {
  const calls = [];
  let tick;
  const { fetchJson } = load(["fetchJson"], {
    setInterval(fn) { tick = fn; return 1; }, clearInterval() { tick = null; },
    fetch: (_url, { signal }) => new Promise(resolve => calls.push({ signal, resolve })),
  });
  const results = Promise.allSettled(Array.from({ length: 10 }, () => fetchJson("/api/inventory")));
  for (let i = 0; i < 600; i++) tick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls.filter(call => call.signal.aborted).length, 4);
  for (let i = 0; i < 580; i++) tick();
  calls.slice(4).forEach(call => call.resolve(httpResponse(200, { current: true })));
  const answers = await results;
  assert.ok(answers.slice(0, 4).every(answer => answer.reason.name === "TimeoutError"));
  assert.ok(answers.slice(4).every(answer => answer.value.current));
  assert.equal(tick, null);
});

test("a forced refresh can outlive a worker and a full source round, then checks without forcing", async () => {
  const state = refreshState(), calls = [], statuses = [];
  let tick;
  const { refreshSnapshot, sandbox } = load(["refreshSnapshot", "checkChange", "fetchJson"], {
    ...refreshContext(state, null, statuses), currentUiScopeKey: () => "scope", statusText: { dataset: {} },
    setInterval(fn) { tick = fn; return 1; }, clearInterval() { tick = null; },
    fetch(url) {
      calls.push(url);
      return calls.length === 1 ? new Promise(() => {}) : httpResponse(200, { current: true });
    },
  });
  const pending = refreshSnapshot(true);
  for (let i = 0; i < 30; i++) tick();
  assert.equal(sandbox.statusText.textContent, "Still waiting for the server...");
  for (let i = 30; i < 899; i++) tick();
  assert.equal(calls.length, 1);
  tick();
  await pending;
  await new Promise(resolve => setImmediate(resolve));
  assert.deepEqual(calls, ["/api/inventory?force=true", "/api/inventory?force=false"]);
  assert.equal(state.applied.current, true);
  assert.match(statuses.at(-1), /result unknown/i);
  assert.equal(tick, null);
});

test("the waiting notice never covers an error, a warning or another action's message", async () => {
  for (const [text, tone, shown] of [
    ["Refreshing...", "info", "Still waiting for the server..."], ["Locate blocked", "error", "Locate blocked"],
    ["Light may be on", "warning", "Light may be on"], ["Saved mapping for slot 01.", "info", "Saved mapping for slot 01."],
  ]) {
    const line = { textContent: "Refreshing...", dataset: { tone: "info" } };
    let tick, answer;
    const context = require("./helpers/page_request")(vm.createContext({
      setInterval(fn) { tick = fn; return 1; }, clearInterval() {}, fetch: () => new Promise((resolve) => { answer = resolve; }),
    }));
    const pending = context.fetchPage("/api/inventory?force=true", { waitStatus: () => line });
    tick();
    Object.assign(line, { textContent: text, dataset: { tone } }); // Something else can speak while this one waits.
    for (let i = 0; i < 40; i++) tick();
    assert.equal(line.textContent, shown);
    assert.equal(line.dataset.tone, tone);
    answer(httpResponse(200, {}));
    await pending;
    assert.equal(line.textContent, text);
  }
  // An error that was there before a save that shows no text of its own.
  const line = { textContent: "Topology error", dataset: { tone: "error" } };
  let tick;
  const context = require("./helpers/page_request")(vm.createContext({ setInterval(fn) { tick = fn; }, clearInterval() {}, fetch: () => new Promise(() => {}) }));
  void context.fetchPage("/api/sas-fabric/aliases", { method: "POST", waitStatus: () => line }, { write: true });
  for (let i = 0; i < 40; i++) tick();
  assert.equal(line.textContent, "Topology error");
});

test("a forced Refresh is never sent twice", async () => {
  const state = refreshState();
  const statuses = [];
  let requests = 0;
  const { refreshSnapshot } = load(["refreshSnapshot"], refreshContext(state, async () => {
    requests += 1;
    throw busy(2);
  }, statuses));

  await refreshSnapshot(true, "manual-refresh");

  // The server already joins the running refresh for a forced read (#1139).
  assert.equal(requests, 1);
  assert.match(statuses.at(-1), /^Refresh failed: The inventory is still refreshing/);
});

test("a background auto-refresh is not retried; its timer tries again", async () => {
  const state = refreshState();
  let requests = 0;
  const { refreshSnapshot } = load(["refreshSnapshot"], refreshContext(state, async () => {
    requests += 1;
    throw busy(2);
  }, []));
  await refreshSnapshot(false, "auto-refresh");
  assert.equal(requests, 1);
});

test("a background auto-refresh clears an earlier refresh failure once the host answers again", async () => {
  const state = refreshState();
  const statusText = { textContent: "", dataset: {} };
  let failedOnce = false;
  const ctx = refreshContext(state, async () => {
    if (!failedOnce) {
      failedOnce = true;
      throw busy(5);
    }
    return { selected_system_id: "system-a", selected_enclosure_id: "enclosure-a", slots: [] };
  }, []);
  ctx.statusText = statusText;
  ctx.setTextIfChanged = (el, text) => { el.textContent = text; };
  delete ctx.setStatus;
  const { refreshSnapshot, setStatus } = load(["setStatus", "refreshSnapshot"], ctx);

  await refreshSnapshot(false, "auto-refresh");
  assert.match(statusText.textContent, /^Refresh failed:/);
  await refreshSnapshot(false, "auto-refresh");
  assert.equal(statusText.textContent, "Up to date.");

  // A non-refresh error (for example a locate failure) still stays visible across background refreshes.
  setStatus("Locate light failed.", "error");
  await refreshSnapshot(false, "auto-refresh");
  assert.equal(statusText.textContent, "Locate light failed.");
});

function storageViewContext(state, fetchJson, statuses) {
  return {
    state,
    fetchJson,
    currentUiScopeKey: () => "scope",
    renderSelectors() {},
    renderAll() {},
    renderStorageViewRuntimeStatus() {},
    buildSelectionParams() { return new URLSearchParams(); },
    applyStorageViewRuntime(payload) { state.storageViewsRuntime = payload; },
    setStatus(message) { statuses.push(message); },
  };
}

// Drive inventory and its detached storage-view read separately. The action owns
// the status line even when a different action finishes while a read is pending.
function actionPage() {
  const state = { ...refreshState(), storageViewsRuntimeRequestToken: 0, autoRefresh: false };
  const statusText = { dataset: {} }, calls = [];
  const fetchJson = url => new Promise((resolve, reject) => calls.push({ url, resolve, reject }));
  const context = {
    ...refreshContext(state, fetchJson, []), ...storageViewContext(state, fetchJson, []),
    statusText, setTextIfChanged(line, text) { line.textContent = text; },
    applySnapshot(snapshot) { state.applied = snapshot; state.mappingReadback = null; },
    resetSasFabricData() {}, invalidateSmartRequests() {}, renderScopeAvailability() {},
    mutationContextIsCurrent: () => false,
  };
  const functions = ["refreshSnapshot", "checkChange", "setStatus", "fetchStorageViewRuntime", "applyMappingChangeSnapshot"];
  const page = load(functions, context);
  return { ...page, state, statusText, calls, check: () => page.checkChange(new Error("Result unknown.")) };
}

const settled = () => new Promise(resolve => setImmediate(resolve));

test("the light warning of a saved assignment and a newer result are both on screen after the readback", async () => {
  const warning = "Saved mapping, but failed to clear the identify LED; see application logs.";
  for (const lost of ["", "before", "after"]) {
    const h = actionPage();
    if (lost === "before") h.check();
    h.applyMappingChangeSnapshot({ scope: "scope", epoch: 0 }, { snapshot: {}, warning });
    if (lost === "after") h.check();
    if (!lost) h.setStatus("Locate light on for slot 00.");
    h.calls.at(-1).resolve({ saved: true });
    await settled();
    assert.equal(h.state.applied.saved, true);
    assert.equal(h.statusText.textContent, `${lost ? "Result unknown." : "Locate light on for slot 00."} ${warning}`, lost);
    assert.equal(h.statusText.dataset.tone, "warning");
  }
  const h = actionPage(); // Nothing newer: the warning alone, as before.
  h.applyMappingChangeSnapshot({ scope: "scope", epoch: 0 }, { snapshot: {}, warning });
  h.calls[0].resolve({ saved: true });
  await settled();
  assert.equal(h.statusText.textContent, warning);
});

test("the read after a light from an outdated page never takes the place of a light's result", async () => {
  for (const end of ["late busy", "draft", "views fail", "readback"]) {
    const h = actionPage();
    if (end === "readback") h.applyMappingChangeSnapshot({ scope: "scope", epoch: 0 }, { snapshot: {} });
    h.setStatus("Locate light on, but another path failed.", "warning");
    void h.refreshSnapshot(false, "locate-led-verify");
    h.setStatus("Could not change the locate light.", "error");
    if (end === "draft") h.state.mappingFormDirty = true;
    const read = h.calls.at(-1);
    if (end === "late busy") read.reject(busy(1));
    else read.resolve({ current: true });
    await settled();
    if (end === "views fail") {
      h.calls.at(-1).reject(new Error("View unavailable"));
      await settled();
    }
    assert.equal(h.statusText.textContent, "Could not change the locate light.", end);
    assert.equal(h.statusText.dataset.tone, "error", end);
    assert.equal(Boolean(h.state.inventoryCheckMissed), ["late busy", "draft"].includes(end), end);
    if (end === "readback") assert.equal(h.state.mappingReadback, null, "the bays come back");
  }
});

test("the reload notice joins a light's warning and replaces an outdated failure", () => {
  for (const [text, tone, refreshErrorShown, shown] of [
    ["Another path failed.", "warning", false, "Another path failed. The app was updated. Reload this page."],
    ["Refresh failed: offline", "error", true, "The app was updated. Reload this page."],
    ["Up to date.", "info", false, "The app was updated. Reload this page."],
  ]) {
    const statusText = { textContent: text, dataset: { tone } };
    const page = load(["noteServerAppVersion", "setStatus"], {
      state: { refreshErrorShown }, statusText, bootstrap: { appVersion: "1" }, renderAppVersionNote() {},
      setTextIfChanged(line, value) { line.textContent = value; },
    });
    page.noteServerAppVersion("2");
    assert.equal(statusText.textContent, shown);
  }
});

test("a refresh that fails behind a newer result says above the grid that the bays may be old", async () => {
  for (const typed of [false, true]) {
    const h = actionPage();
    const refresh = h.refreshSnapshot(true, "manual-refresh");
    h.setStatus("Light confirmed.");
    h.state.mappingFormDirty = typed;
    if (typed) h.calls[0].resolve({});
    else h.calls[0].reject(new Error("offline"));
    await refresh;
    assert.equal(h.statusText.textContent, "Light confirmed.");
    assert.equal(h.state.inventoryCheckMissed, true);
    const later = h.refreshSnapshot(true, "manual-refresh"); // Pressed after the result, so it speaks as always.
    h.calls[1].reject(new Error("offline"));
    await later;
    assert.match(h.statusText.textContent, /^Refresh failed/);
  }
});
for (const first of [true, false]) {
  test(`typing during an action check keeps the result (second action first: ${first})`, async () => {
    const h = actionPage();
    h.check();
    h.state.mappingFormDirty = true;
    if (first) h.setStatus("Off refused.", "error");
    h.calls[0].resolve({});
    await settled();
    assert.equal(h.statusText.textContent, first ? "Off refused." : "Result unknown.");
    assert.equal(h.state.applied, undefined);
    assert.equal(h.state.mappingFormDirty, true);
  });

  for (const draft of [false, true]) {
    test(`a late view failure stays by the grid (draft: ${draft}, second action first: ${first})`, async () => {
      const h = actionPage();
      h.state.storageViewsRuntimeLoading = true;
      h.check();
      h.state.mappingFormDirty = draft;
      h.calls[0].resolve({});
      await settled();
      assert.match(h.calls[1].url, /storage-views/);
      if (first) h.setStatus("Off refused.", "error");
      const before = h.statusText.textContent;
      h.calls[1].reject(new Error("View unavailable"));
      await settled();
      assert.equal(h.state.storageViewsRuntimeError, "View unavailable");
      assert.equal(h.state.storageViewsRuntimeLoading, false);
      assert.equal(h.statusText.textContent, before);
      if (!first) h.setStatus("Off refused.", "error");
      assert.equal(h.statusText.textContent, "Off refused.");
    });
  }

  test(`a saved assignment still gets a busy retry (lost reply first: ${first})`, async () => {
    const h = actionPage();
    if (first) h.check();
    h.applyMappingChangeSnapshot({ scope: "scope" }, { snapshot: {} });
    if (!first) h.check();
    assert.equal(h.calls.length, 2);
    h.calls[1].reject(busy(1));
    await settled();
    h.calls[0].resolve({ old: true });
    assert.ok(h.state.mappingReadback);
    h.calls[2].resolve({ saved: true });
    await settled();
    assert.equal(h.state.mappingReadback, null);
    assert.equal(h.state.applied.saved, true);
    assert.equal(h.state.refreshesInFlight, 0);
    if (!first) assert.equal(h.statusText.textContent, "Result unknown.");
  });
}

for (const [reason, error] of [["manual-refresh", false], ["auto-refresh", true], ["system-switch", false], ["enclosure-switch", true]]) {
  test(`a lost reply supersedes ${reason} immediately`, async () => {
    const h = actionPage();
    const old = h.refreshSnapshot(reason === "manual-refresh", reason);
    h.check();
    if (error) h.calls[0].reject(new Error("Old failure"));
    else h.calls[0].resolve({ old: true });
    await old;
    assert.equal(h.statusText.textContent, "Result unknown.");
    assert.equal(h.state.applied, undefined);
    h.calls[1].resolve({ current: true });
    await settled();
    assert.equal(h.state.applied.current, true);
    assert.equal(h.statusText.textContent, "Result unknown.");
  });
}

test("a timeout on manual recovery starts a readback even after the previous one failed", async () => {
  const h = actionPage();
  h.applyMappingChangeSnapshot({ scope: "scope" }, { snapshot: {} });
  h.calls[0].reject(new Error("offline"));
  await settled();
  assert.ok(h.state.mappingReadback);
  const retry = h.refreshSnapshot(true);
  h.calls[1].reject(Object.assign(new Error("Result unknown."), {unknown: true}));
  await retry;
  assert.equal(h.calls.length, 3);
  assert.match(h.calls[2].url, /force=false/);
  h.calls[2].resolve({ current: true });
  await settled();
  assert.equal(h.state.mappingReadback, null);
  assert.equal(h.statusText.textContent, "Result unknown.");
});

for (const during of [false, true]) {
  test(`a saved snapshot cannot swallow a lost light check (during save: ${during})`, async () => {
    const h = actionPage();
    if (!during) void h.refreshSnapshot(false);
    const mutation = {scope: "scope", epoch: h.state.latestRefreshToken};
    h.sandbox.mutationContextIsCurrent = m => m.epoch === h.state.latestRefreshToken;
    if (during) h.check();
    h.applyMappingChangeSnapshot(mutation, { snapshot: { old: true } });
    if (!during) h.check();
    const reads = h.calls.filter(c => c.url.startsWith("/api/inventory"));
    assert.equal(reads.length, 2);
    reads[1].resolve({ lit: true });
    reads[0].resolve({ old: true });
    await settled();
    assert.equal(h.state.applied.lit, true);
    assert.equal(h.statusText.textContent, "Result unknown.");
    assert.equal(h.state.mappingReadback, null);
  });
}

for (const first of [false, true]) {
  test(`a routine view failure cannot erase a later result (check finished: ${first})`, async () => {
    const h = actionPage();
    const views = h.fetchStorageViewRuntime();
    h.check();
    if (first) { h.calls[1].resolve({}); await settled(); }
    h.calls[0].reject(new Error("Views down"));
    await views;
    assert.equal(h.statusText.textContent, "Result unknown.");
    if (!first) h.calls[1].resolve({});
    await settled();
    h.calls[2].reject(new Error("Still down"));
    await settled();
    assert.equal(h.state.storageViewsRuntimeError, "Still down");
    assert.equal(h.statusText.textContent, "Result unknown.");
  });
}

test("a read that predates a light refusal cannot report progress, failure or success over it", async () => {
  const h = actionPage();
  const read = h.refreshSnapshot(false, "system-switch");
  h.setStatus("Off refused.", "error");
  h.calls[0].reject(busy(1));
  await settled();
  assert.equal(h.statusText.textContent, "Off refused.");
  h.calls[1].resolve({});
  await read;
  h.calls[2].reject(new Error("Views down"));
  await settled();
  assert.equal(h.statusText.textContent, "Off refused.");
  const next = h.refreshSnapshot(true);
  assert.equal(h.statusText.textContent, "Loading...");
  h.calls[3].resolve({});
  await next;
  assert.equal(h.statusText.textContent, "Up to date.");
});

test("a confirmed light replaces an older check of a different bay, not its result", async () => {
  const { state, sandbox, check, calls } = actionPage();
  const slot = { slot: 1, slot_label: "01", led_supported: true };
  state.snapshot = { slots: [slot], selected_system_id: state.selectedSystemId, selected_enclosure_id: state.selectedEnclosureId };
  state.selectedSlot = 0;
  check();
  state.selectedSlot = 1;
  Object.assign(sandbox, { getSelectedLiveSlot: () => slot, writeBlockedByPolicy: () => false,
    ledBootstrapWriteReason: () => "", captureMutationContext: () => ({scope: "scope", systemId: state.selectedSystemId}),
    inventoryScopeMatchesSelection: () => true, isSelectedBay: () => false, finishMutationContext() {},
    detailLedControls: { getBoundingClientRect: () => ({top: -1}) }, locateLightSourceLabel: () => "test",
    sendScopedRequest: async () => ({slot: 1, confirmed: true, identify_active: true}),
  });
  vm.runInContext(["cloneJsonValue", "snapshotReuseCacheKey", "sendLedAction"].map(functionSource).join("\n"), sandbox);
  await sandbox.sendLedAction("IDENTIFY");
  calls[0].resolve({ old: true });
  await settled();
  assert.equal(slot.identify_active, true);
  assert.equal(state.applied, undefined);
  assert.equal(calls.length, 2);
  calls[1].resolve({ checkedBoth: true });
  await settled();
  assert.equal(state.applied.checkedBoth, true);
  assert.equal(state.refreshesInFlight, 0);
});

test("a storage-view load answered 'still refreshing' is retried; a forced one is not", async () => {
  for (const force of [false, true]) {
    const state = { snapshotMode: false, selectedSystemId: "system-a", storageViewsRuntimeRequestToken: 0 };
    const statuses = [];
    let requests = 0;
    const { fetchStorageViewRuntime } = load(["fetchStorageViewRuntime"], storageViewContext(state, async () => {
      requests += 1;
      if (requests === 1) throw busy(2);
      return { system_id: "system-a", views: [] };
    }, statuses));

    await fetchStorageViewRuntime(force, false);

    if (force) {
      assert.equal(requests, 1);
      assert.match(state.storageViewsRuntimeError, /still refreshing/);
    } else {
      assert.equal(requests, 2);
      assert.equal(state.storageViewsRuntimeError, null);
      assert.deepEqual(state.storageViewsRuntime, { system_id: "system-a", views: [] });
      assert.ok(statuses.some((message) => /^Loading storage views\.\.\. The inventory is still refreshing/.test(message)), statuses);
    }
  }
});

test("a SMART batch answered 'still refreshing' is retried while its prefetch run is current", async () => {
  let requests = 0;
  let current = true;
  const { requestSmartBatchForSlots } = load(["requestSmartBatchForSlots"], {
    STORAGE_VIEW_SMART_READS: 3, SMART_BATCH_REQUEST_MAX_CONCURRENCY: 4,
    JSON,
    sendScopedRequest: async (url, options) => {
      requests += 1;
      assert.equal(url, "/api/slots/smart-batch");
      assert.deepEqual(JSON.parse(options.body).slots, [3, 4]);
      if (requests === 1) throw busy(1);
      return { summaries: [] };
    },
  });
  const slots = [{ slot: 3 }, { slot: 4 }];
  assert.deepEqual(await requestSmartBatchForSlots(slots, () => current), { summaries: [] });
  assert.equal(requests, 2);

  requests = 0;
  current = true;
  const replaced = requestSmartBatchForSlots(slots, () => current);
  current = false;
  await assert.rejects(replaced, /still refreshing/);
  assert.equal(requests, 1);
});

// Batch reads collect several disks. A slow cold reply is not a timed-out bay,
// and a real timeout may retry this read, never another run's batch.
function smartBatchHarness(read, extra = {}) {
  return load(["requestSmartBatchForSlots"], {
    STORAGE_VIEW_SMART_READS: 3, SMART_BATCH_REQUEST_MAX_CONCURRENCY: 2, sendScopedRequest: read, ...extra,
  });
}

const batchSlots = [{ slot: 3 }, { slot: 4 }];
const batchTimeout = () => new DOMException("batch deadline expired", "TimeoutError");

test("a cold SMART batch can finish after the single-bay deadline without aborting", async () => {
  const deadlines = [];
  const { requestSmartBatchForSlots } = smartBatchHarness(async (_url, { signal }) => {
    signal.throwIfAborted();
    return { summaries: [] };
  }, { AbortSignal: { timeout(ms) {
    deadlines.push(ms);
    return ms <= 30000 ? AbortSignal.abort(batchTimeout()) : AbortSignal.timeout(ms);
  } } });
  assert.deepEqual(await requestSmartBatchForSlots(batchSlots), { summaries: [] });
  assert.deepEqual(deadlines, [60000]);
});

test("a timed-out SMART batch retries the same bays with a fresh signal", async () => {
  const requests = [];
  const { requestSmartBatchForSlots } = smartBatchHarness(async (url, options) => {
    assert.equal(url, "/api/slots/smart-batch");
    assert.equal(options.method, "POST");
    requests.push(options);
    if (requests.length === 1) throw batchTimeout();
    return { summaries: [{ slot: 3, summary: { available: true } }] };
  });
  const result = await requestSmartBatchForSlots(batchSlots);
  assert.equal(result.summaries[0].summary.available, true);
  assert.equal(requests.length, 2);
  assert.equal(requests[0].body, requests[1].body);
  assert.deepEqual(JSON.parse(requests[1].body), { slots: [3, 4], max_concurrency: 2 });
  assert.notEqual(requests[0].signal, requests[1].signal);
});

test("a SMART batch gets only one timeout retry even across a busy response", async () => {
  const timeout = batchTimeout();
  let reads = 0;
  const { requestSmartBatchForSlots, waits } = smartBatchHarness(async () => {
    reads += 1;
    if (reads === 2) throw busy(2);
    throw timeout;
  });
  await assert.rejects(requestSmartBatchForSlots(batchSlots), error => error === timeout);
  assert.equal(reads, 3);
  assert.deepEqual(waits, [1000, 2000]);
});

test("a SMART batch superseded during timeout backoff sends no retry", async () => {
  const timeout = batchTimeout();
  let reads = 0, current = true;
  const { requestSmartBatchForSlots } = smartBatchHarness(async () => { reads += 1; throw timeout; }, {
    waitMs: async () => { current = false; },
  });
  await assert.rejects(requestSmartBatchForSlots(batchSlots, () => current), error => error === timeout);
  assert.equal(current, false, "the obsolete run reached timeout backoff");
  assert.equal(reads, 1);
});

// Storage-view SMART (#1144 follow-up). A storage-view slot cannot be matched
// to a disk until the inventory view exists, so with no cached view its SMART
// read answers the retryable 503. The caller used to store that answer as the
// slot's SMART data for the full SMART cache lifetime, so the panel kept
// saying "still refreshing" long after the refresh had finished.

const STORAGE_VIEW = { id: "synthetic-view", backing_enclosure_id: null };
const STORAGE_VIEW_SLOT = { slot_index: 2, serial: "SYNTH-0002" };
const SMART_CACHE_KEY = "system-a|storage-view|synthetic-view||2||synth-0002";

function storageViewSmartHarness(fetchJson, { clock = { now: 1_000_000 } } = {}) {
  const state = {
    snapshotMode: false,
    smartSummaries: {},
    smartSummaryGeneration: 1,
    selectedStorageViewRuntimeId: STORAGE_VIEW.id,
    selectedSlot: STORAGE_VIEW_SLOT.slot_index,
    hoveredSlot: null,
    heatmap: { enabled: false },
  };
  const rendered = [];
  const loaded = load([
    "smartSummaryAgeMs",
    "isSmartEntryCurrent",
    "isSmartEntryInFlight",
    "smartEntryNeedsRead", "startSmartRead", "settleSmartRead",
    "ensureStorageViewSmartSummary",
  ], {
    state,
    fetchJson,
    encodeURIComponent,
    Date: { now: () => clock.now },
    SMART_SUMMARY_CACHE_TTL_MS: 300_000,
    getStorageViewSmartCacheKey: () => SMART_CACHE_KEY,
    buildSelectionParams: () => new URLSearchParams("system_id=system-a"),
    renderDetail() {
      // The detail panel asks for SMART on every render, as the page does.
      rendered.push({ ...state.smartSummaries[SMART_CACHE_KEY] });
      void loaded.ensureStorageViewSmartSummary(STORAGE_VIEW, STORAGE_VIEW_SLOT);
    },
    refreshHoveredTooltip() {},
    getLiveBackedStorageViewSlot: () => null,
    refreshGridTileAriaLabel() {},
    slotAccessibleName: () => "",
    buildStorageViewRuntimeTooltip: () => "",
    refreshHeatmapTileOverlays() {},
  });
  return { ...loaded, state, rendered, clock };
}

test("storage-view SMART answered 'still refreshing' is retried with the wait shown", async () => {
  const urls = [];
  const harness = storageViewSmartHarness(async (url) => {
    urls.push(url);
    if (urls.length === 1) throw busy(2);
    return { available: true, temperature_c: 31 };
  });

  await harness.ensureStorageViewSmartSummary(STORAGE_VIEW, STORAGE_VIEW_SLOT);

  assert.equal(urls.length, 2);
  assert.ok(urls.every((url) => url === "/api/storage-views/synthetic-view/slots/2/smart?system_id=system-a"), urls);
  assert.deepEqual(harness.waits, [2000]);
  // While it waited, the panel showed the slot as loading and said why.
  const waiting = harness.rendered.find((entry) => entry.loading && entry.retryNote);
  assert.ok(waiting, JSON.stringify(harness.rendered));
  assert.match(waiting.retryNote, /still refreshing.*again in 2 s.*retry 1 of 3/);
  const entry = harness.state.smartSummaries[SMART_CACHE_KEY];
  assert.deepEqual({ ...entry.data }, { available: true, temperature_c: 31 });
  assert.equal(entry.loading, false);
  assert.equal(harness.isSmartEntryCurrent(entry), true);
});

test("storage-view SMART that stays 'still refreshing' is not kept as the slot's data", async () => {
  let requests = 0;
  const harness = storageViewSmartHarness(async () => {
    requests += 1;
    if (requests <= constantValue("BUSY_READ_RETRY_LIMIT") + 1) throw busy(2);
    return { available: true, temperature_c: 33 };
  });

  await harness.ensureStorageViewSmartSummary(STORAGE_VIEW, STORAGE_VIEW_SLOT);

  // The same bounded policy as the page's other reads, then it gives up...
  assert.equal(requests, constantValue("BUSY_READ_RETRY_LIMIT") + 1);
  const failed = harness.state.smartSummaries[SMART_CACHE_KEY];
  assert.equal(failed.loading, false);
  assert.match(failed.data.message, /still refreshing/);
  // ...but the answer is not current SMART data, and the re-render that
  // shows it does not start another round at once.
  assert.equal(harness.isSmartEntryCurrent(failed), false);
  assert.equal(requests, constantValue("BUSY_READ_RETRY_LIMIT") + 1);

  // After the server's Retry-After, the next look at the slot reads again.
  harness.clock.now += 2000;
  await harness.ensureStorageViewSmartSummary(STORAGE_VIEW, STORAGE_VIEW_SLOT);
  assert.equal(requests, constantValue("BUSY_READ_RETRY_LIMIT") + 2);
  const entry = harness.state.smartSummaries[SMART_CACHE_KEY];
  assert.deepEqual({ ...entry.data }, { available: true, temperature_c: 33 });
  assert.equal(harness.isSmartEntryCurrent(entry), true);
});

test("storage-view SMART stops retrying once another request owns the slot", async () => {
  let requests = 0;
  let harness;
  harness = storageViewSmartHarness(async () => {
    requests += 1;
    // A scope change drops in-flight SMART entries.
    delete harness.state.smartSummaries[SMART_CACHE_KEY];
    throw busy(2);
  });
  await harness.ensureStorageViewSmartSummary(STORAGE_VIEW, STORAGE_VIEW_SLOT);
  assert.equal(requests, 1);
  assert.equal(harness.state.smartSummaries[SMART_CACHE_KEY], undefined);
});

test("storage-view SMART still keeps an error that waiting will not clear", async () => {
  let requests = 0;
  const harness = storageViewSmartHarness(async () => {
    requests += 1;
    throw Object.assign(new Error("synthetic fault"), { status: 400 });
  });
  await harness.ensureStorageViewSmartSummary(STORAGE_VIEW, STORAGE_VIEW_SLOT);
  assert.equal(requests, 1);
  const entry = harness.state.smartSummaries[SMART_CACHE_KEY];
  assert.match(entry.data.message, /synthetic fault/);
  assert.equal(harness.isSmartEntryCurrent(entry), true);
});

test("the SMART note and tooltip say a storage-view SMART read is waiting to retry", () => {
  const { buildSmartNoteText, appendSmartTooltipMetrics } = load(["buildSmartNoteText", "appendSmartTooltipMetrics"], {
    Number, String,
  });
  const retryNote = "The inventory is still refreshing. Trying again in 2 s (retry 1 of 3).";
  assert.equal(buildSmartNoteText({ led_supported: true }, { loading: true, data: null, retryNote }), retryNote);
  // A settled entry never repeats an old wait.
  assert.equal(buildSmartNoteText({ led_supported: true }, { loading: false, data: { available: true }, retryNote }), "");
  const lines = [];
  appendSmartTooltipMetrics(lines, {}, { loading: true, retryNote });
  assert.deepEqual(lines, ["SMART: loading...", retryNote]);
});
