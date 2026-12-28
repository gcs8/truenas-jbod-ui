"use strict";

// The main page's pure SMART value formatters live in app_smart_formatters.js
// (#1345). The module loads on its own (browser global or CommonJS), app.js
// takes the same names from it, and the live and saved pages load it first.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const MODULE_PATH = path.join(ROOT, "app/static/app_smart_formatters.js");
const APP_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/app.js"), "utf8");
const BASE_TEMPLATE = fs.readFileSync(path.join(ROOT, "app/templates/base.html"), "utf8");

const NAMES = [
  "ANNUALIZED_MIN_POWER_ON_HOURS", "smartDiskId", "mergeSmartReading", "diskHealthView", "collectSmart",
  "smartFieldNotRead", "smartNotReadOr", "formatTemperatureValue", "formatSmartTestOverview", "formatLastSmartTestValue", "formatPowerOnValue",
  "formatPowerCycleValue", "formatPowerOnResetsValue", "formatSectorSizeValue", "formatRotationValue",
  "formatFormFactorValue", "formatBooleanFlagValue", "formatCacheFlagValue", "formatReadCacheValue",
  "formatWritebackCacheValue", "formatTrimSupportedValue", "formatHexIdentifier", "formatTransportValue",
  "formatLogicalUnitIdValue", "formatSasAddressValue",
  "formatMetricBytes", "formatOptionalCount", "formatEnduranceValue", "formatAvailableSpareValue", "formatBytesValue",
  "formatBytesWrittenValue", "formatBytesReadValue", "computeAnnualizedBytes", "formatAnnualizedReadValue",
  "formatAnnualizedWriteValue", "formatEstimatedRemainingWriteValue", "formatReadCommandsValue",
  "formatWriteCommandsValue", "formatReadErrorCountValue", "formatWriteErrorCountValue", "readErrorCountLabel",
  "writeErrorCountLabel", "formatMediaErrorsValue", "formatPredictiveErrorsValue", "formatNonMediumErrorsValue",
  "formatUnsafeShutdownsValue", "formatHardwareResetsValue", "formatInterfaceCrcErrorsValue",
  "formatSmartHealthStatusValue",
  "nullableMetricNumber",
  "formatAttachedSasAddressValue", "formatLinkRateValue", "formatNamespaceNguidValue", "formatNamespaceEui64Value",
  "formatFirmwareValue", "formatProtocolVersionValue", "formatWarningTemperatureValue", "formatCriticalTemperatureValue",
  "appendSmartTooltipMetrics",
];

test("one disk's dated SMART result wins through partial reads, expiry and a path change", () => {
  const { diskHealthView, mergeSmartReading, smartDiskId } = require(MODULE_PATH);
  const disk = { state: "unknown", present: true, serial: "SANITIZED-A", gptid: "/dev/nvme0n1" };
  const reading = (word, at) => ({ available: true, serial: disk.serial, smart_health_status: word,
    health_read_at: at, health_age_ms: 0, temperature_c: 32 });
  const passed = reading("PASSED", 10), failed = reading("FAILED", 20);
  const view = (answer, at = 40, slot = disk) => diskHealthView(slot, answer, new Date(at).toISOString());
  assert.equal(view(null).state, "unknown");
  assert.equal(view(passed).state, "healthy");
  assert.equal(view(passed, 3600010).state, "unknown");
  assert.equal(view({ ...passed, unread_fields: ["smart_health_status"] }).state, "unknown");
  for (const mask of [0, 4, 32, 64, 128]) {
    assert.equal(view({ ...passed, smartctl_exit_status: mask, unread_fields: ["temperature_c"] }).state, "healthy");
  }
  for (const mask of [1, 2]) assert.equal(view({ ...passed, smartctl_exit_status: mask }).state, "unknown");
  for (const mask of [8, 16]) assert.equal(view({ ...passed, smartctl_exit_status: mask }).state, "fault");
  assert.equal(view(failed, 500).state, "fault");
  assert.equal(view(failed, 40, { ...disk, serial: "SANITIZED-B" }).state, "unknown");
  assert.equal(smartDiskId({ gptid: "/dev/nvme0n1" }), null);
  assert.equal(smartDiskId({ gptid: "da0" }), null);
  assert.equal(view({ ...passed, logical_unit_id: "1" }, 40, { ...disk, logical_unit_id: "2" }).state, "unknown");
  for (const gptid of ["wwn-0x" + "a".repeat(16), "nvme-eui." + "b".repeat(16), "scsi-3" + "c".repeat(16), "diskid/DISK-SANITIZED", "gpti...ff00"]) {
    const row = { ...passed, serial: null, gptid };
    assert.equal(view(row, 40, { ...disk, serial: null, gptid }).state, "healthy");
  }
  assert.equal(smartDiskId(disk), smartDiskId({ ...disk, gptid: "/dev/nvme1n1" }));
  let result = mergeSmartReading(passed, failed, 40);
  for (const attempt of [null, { available: false }, reading("STANDBY", 25), passed, reading("PASSED", 20),
      { ...reading("PASSED", 28), smartctl_exit_status: 2 }, { ...reading(null, 30), temperature_c: 77 }]) {
    result = mergeSmartReading(result, attempt, 40);
    assert.equal(view(result).state, "fault");
    assert.equal(result.health_read_at, 20);
    assert.equal(result.smart_health_status, "FAILED");
  }
  assert.equal(result.temperature_c, 77);
  assert.equal(view(mergeSmartReading(result, { ...reading("PASSED", 30), health_age_ms: 3600000 }), 131).state, "fault");
  const recovery = mergeSmartReading(result, reading("PASSED", 35), 40);
  assert.equal(view(recovery).state, "healthy");
  assert.equal(view(recovery, 40, { ...disk, state: "fault", health: "ONLINE" }).state, "fault");
  assert.equal(view({ ...passed, predictive_errors: 2 }).state, "healthy");
});

test("a stale batch gets one pickup; desktop clock skew affects neither order nor age", async () => {
  for (const skew of [-600000, -500, 360000]) {
    let tick = 10;
    const at = 1700000000000;
    const sandbox = vm.createContext({ AbortController, AbortSignal, performance: { now: () => tick }, Date: class extends Date { static now() { return at + skew; } } });
    vm.runInContext(fs.readFileSync(MODULE_PATH, "utf8"), sandbox);
    const { mergeSmartReading, diskHealthView, collectSmart } = sandbox.AppSmartFormatters;
    const disk = { serial: "SANITIZED-A", state: "unknown" };
    const pass = { available: true, serial: disk.serial, smart_health_status: "PASSED", health_read_at: at,
      refresh_pending: true, health_age_ms: 330000 };
    const failed = { ...pass, health_read_at: at + 330000, health_age_ms: 0, smart_health_status: "FAILED" };
    const batch = summary => ({ summaries: [0, 1].map(slot => ({ slot, summary: { ...summary } })) });
    let calls = 0;
    const reply = await collectSmart(batch(pass), async () => { calls++; return batch(failed); });
    for (const { summary } of reply.summaries) {
      const seen = mergeSmartReading(null, summary);
      assert.equal(diskHealthView(disk, seen).state, "healthy");
      const fault = mergeSmartReading(seen, await summary.pickup);
      assert.equal(diskHealthView(disk, fault).state, "fault");
      const recovery = mergeSmartReading(fault, { ...pass, health_age_ms: 0, health_read_at: at + 331000 });
      assert.equal(diskHealthView(disk, recovery).state, "healthy");
      tick += 3600000;
      assert.equal(diskHealthView(disk, recovery).label, "Last SMART passed");
    }
    assert.equal(calls, 1);
  }
});

test("a queued pickup starts with its own deadline, a cancelled one doesn't run on, one bay never queues", async () => {
  const { collectSmart, mergeSmartReading } = require(MODULE_PATH);
  const timedOut = AbortSignal.abort(new DOMException("late", "TimeoutError"));
  const stale = { available: true, serial: "SANITIZED-A", smart_health_status: "PASSED", health_read_at: 1, health_age_ms: 0, refresh_pending: true };
  const failed = { ...stale, refresh_pending: false, health_read_at: 2, smart_health_status: "FAILED" };
  const release = [], started = [];
  const batches = await Promise.all([0, 1, 2].map((slot) => collectSmart({ summaries: [{ slot, summary: { ...stale } }] }, (signal) => {
    started.push(signal.aborted);
    return new Promise((resolve) => release.push(() => resolve({ summaries: [{ slot, summary: failed }] })));
  }, timedOut)));
  await new Promise(setImmediate);
  assert.deepEqual(started, [false, false], "two batch pickups at once");
  // Item 1 & 2: selected bay returns stale immediately and uses one extra pickup lane.
  let releaseSelected;
  const selectedReply = await collectSmart({ ...stale }, () => new Promise((resolve) => { releaseSelected = () => resolve(failed); }));
  assert.equal(selectedReply.smart_health_status, "PASSED", "selected bay shows stale at once");
  assert.equal(typeof selectedReply.pickup?.then, "function");
  await new Promise(setImmediate);
  assert.equal(typeof releaseSelected, "function", "selected bay doesn't wait behind two background pickups");
  releaseSelected();
  assert.equal((await selectedReply.pickup).smart_health_status, "FAILED");
  // Item 2: background single-bay pickups share the same two-lane background cap with batches.
  let bgSingleStarted = false;
  const bgSingle = await collectSmart({ ...stale }, async () => { bgSingleStarted = true; return failed; }, undefined, { background: true, kind: "view", wave: 1 });
  await new Promise(setImmediate);
  assert.equal(bgSingleStarted, false, "background single-bay waits while two background lanes are busy");
  release.shift()();
  await new Promise(setImmediate);
  assert.deepEqual(started, [false, false, false], "the third starts with a live signal");
  release.forEach((done) => done());
  assert.equal((await batches[2].summaries[0].summary.pickup).smart_health_status, "FAILED");
  assert.equal((await bgSingle.pickup).smart_health_status, "FAILED");
  const failedPickup = await collectSmart({ ...stale }, () => { throw new Error("no signal"); });
  assert.equal(failedPickup.smart_health_status, "PASSED", "a failed pickup keeps the reading");
  assert.equal(await failedPickup.pickup, null);
  // Item 5: leaving the page aborts an in-flight pickup and skips an already-cancelled one.
  const page = new AbortController();
  let running, skipped = true;
  const active = await collectSmart({ ...stale }, async (signal) => { running = signal; page.abort(); return failed; }, page.signal);
  await active.pickup;
  assert.equal(running.aborted, true, "leaving the page's request ends its pickup");
  const afterAbort = await collectSmart({ ...stale }, async () => { skipped = false; return failed; }, page.signal);
  assert.equal(await afterAbort.pickup, undefined);
  assert.equal(skipped, true, "already-cancelled pickup never calls request");
  // Item 7: an empty pickup reply does not add a false 'Health not reported' note.
  const passed = mergeSmartReading(null, stale);
  assert.equal(mergeSmartReading(passed, { available: false, message: null }).keptNote, undefined);
  assert.equal(mergeSmartReading(passed, { available: false, message: "SSH failed" }).keptNote, "Latest SMART read: SSH failed");
});

test("a new pickup wave replaces waiting pickups of the old wave", async () => {
  const { collectSmart } = require(MODULE_PATH);
  const stale = { available: true, serial: "SANITIZED-A", smart_health_status: "PASSED", health_read_at: 1, health_age_ms: 0, refresh_pending: true };
  const fresh = { ...stale, refresh_pending: false, health_read_at: 2, smart_health_status: "FAILED" };
  const release = [], started = [];
  const enqueue = (wave, slot) => collectSmart(
    { summaries: [{ slot, summary: { ...stale } }] },
    () => {
      started.push(`${wave}:${slot}`);
      return new Promise((resolve) => release.push(() => resolve({ summaries: [{ slot, summary: fresh }] })));
    },
    undefined,
    { background: true, kind: "batch", wave }
  );
  const wave1 = await Promise.all([0, 1, 2, 3].map((slot) => enqueue(1, slot)));
  await new Promise(setImmediate);
  assert.deepEqual(started, ["1:0", "1:1"]);
  const wave2 = await enqueue(2, 0);
  assert.equal(await wave1[2].summaries[0].summary.pickup, undefined, "waiting old-wave pickup is replaced");
  assert.equal(await wave1[3].summaries[0].summary.pickup, undefined, "waiting old-wave pickup is replaced");
  release.shift()();
  await new Promise(setImmediate);
  assert.deepEqual(started, ["1:0", "1:1", "2:0"], "new wave runs instead of old waiting pickups");
  release.forEach((done) => done());
  assert.equal((await wave2.summaries[0].summary.pickup).smart_health_status, "FAILED");
});

test("dropped follow-ups resolve to undefined without evicting a live wave, distinct from failed null", async () => {
  const { collectSmart } = require(MODULE_PATH);
  const stale = { available: true, serial: "SANITIZED-A", smart_health_status: "PASSED", health_read_at: 1, health_age_ms: 0, refresh_pending: true };
  const fresh = { ...stale, refresh_pending: false, health_read_at: 2, smart_health_status: "FAILED" };
  let releaseAfter;
  const after = new Promise((resolve) => { releaseAfter = resolve; });
  let currentA = true, startedA = 0, startedB = 0;
  const pool = { active: 0, limit: 1, wake: [] };
  const deferredA = await collectSmart({ ...stale }, async () => { startedA += 1; return fresh; }, undefined,
    { background: true, kind: "view", wave: "A", after, isCurrent: () => currentA, pool });
  currentA = false;
  const liveB = await collectSmart({ ...stale }, async () => { startedB += 1; return fresh; }, undefined,
    { background: true, kind: "view", wave: "B", isCurrent: () => true, pool });
  const lateA = await collectSmart({ ...stale }, async () => { startedA += 1; return fresh; }, undefined,
    { background: true, kind: "view", wave: "A", isCurrent: () => currentA, pool });
  releaseAfter();
  assert.equal(await deferredA.pickup, undefined, "dropped deferred pickup resolves undefined");
  assert.equal(await lateA.pickup, undefined, "dropped late pickup resolves undefined");
  assert.equal((await liveB.pickup).smart_health_status, "FAILED", "late dead wave does not evict live wave");
  assert.equal(startedA, 0);
  assert.equal(startedB, 1);
  const failed = await collectSmart({ ...stale }, async () => { throw new Error("boom"); }, undefined,
    { background: true, kind: "view", wave: "B", isCurrent: () => true });
  assert.equal(await failed.pickup, null, "failed pickup still resolves null");
});

test("pickup cancellation still works without AbortSignal.any and detaches abort listeners", async () => {
  const noAnySignal = { timeout: AbortSignal.timeout.bind(AbortSignal), abort: AbortSignal.abort.bind(AbortSignal) };
  const sandbox = vm.createContext({ AbortController, AbortSignal: noAnySignal, DOMException, setTimeout, clearTimeout });
  vm.runInContext(fs.readFileSync(MODULE_PATH, "utf8"), sandbox);
  const { collectSmart } = sandbox.AppSmartFormatters;
  const stale = { available: true, serial: "SANITIZED-A", smart_health_status: "PASSED", health_read_at: 1, health_age_ms: 0, refresh_pending: true };
  let added = 0, removed = 0, seenSignal;
  const ctrl = new AbortController();
  const wrapped = {
    get aborted() { return ctrl.signal.aborted; },
    get reason() { return ctrl.signal.reason; },
    addEventListener(type, fn, opts) { added += 1; ctrl.signal.addEventListener(type, fn, opts); },
    removeEventListener(type, fn) { removed += 1; ctrl.signal.removeEventListener(type, fn); },
  };
  const reply = await collectSmart({ ...stale }, async (sig) => { seenSignal = sig; return { ...stale, refresh_pending: false }; }, wrapped);
  await reply.pickup;
  assert.equal(seenSignal.aborted, false);
  assert.equal(added, 1);
  assert.equal(removed, 1, "abort listener detached on completion");
  const ctrl2 = new AbortController();
  let midSignal;
  const reply2 = await collectSmart({ ...stale }, async (sig) => { midSignal = sig; ctrl2.abort("switch"); return null; }, ctrl2.signal);
  await reply2.pickup;
  assert.equal(midSignal.aborted, true, "cancellation propagates without AbortSignal.any");
});

test("sleep counts toward pass age even when the monotonic clock pauses", () => {
  let wall = 100000, mono = 0;
  const page = vm.createContext({ performance: { now: () => mono }, Date: class extends Date { static now() { return wall; } } });
  vm.runInContext(fs.readFileSync(MODULE_PATH, "utf8"), page);
  const { diskHealthView, mergeSmartReading } = page.AppSmartFormatters;
  const pass = mergeSmartReading(null, { available: true, serial: "SANITIZED-A", health_read_at: 1, health_age_ms: 0, smart_health_status: "PASSED" });
  const disk = { serial: pass.serial, state: "unknown" };
  assert.equal(diskHealthView(disk, pass).state, "healthy");
  wall += 90 * 60000;
  assert.equal(diskHealthView(disk, mergeSmartReading(pass, { available: false })).label, "Last SMART passed");
  wall = 0;
  mono = 3600000;
  assert.equal(diskHealthView(disk, pass).state, "unknown");
});

test("LUN spelling does not hide FAILED or join a different LUN", () => {
  const { diskHealthView, smartDiskId } = require(MODULE_PATH);
  const lun = "5000c500" + "00008100";
  const disk = { state: "healthy", serial: "SANITIZED-A", logical_unit_id: "3" + lun };
  for (const prefix of ["0x", "naa.", "wwn-0x", "scsi-3"]) {
    const failed = { ...disk, available: true, logical_unit_id: prefix + lun, health_read_at: 1, smart_health_status: "FAILED" };
    assert.equal(smartDiskId(disk), smartDiskId(failed));
    assert.equal(diskHealthView(disk, failed).state, "fault");
    assert.equal(diskHealthView({ ...disk, logical_unit_id: lun + "1" }, failed).state, "healthy");
  }
  const reading = (logical_unit_id) => ({ ...disk, available: true, logical_unit_id, health_read_at: 1, smart_health_status: "FAILED" });
  const padded = { ...disk, logical_unit_id: "0x" + "1".padStart(16, "0") };
  assert.equal(diskHealthView(padded, reading("0x1")).state, "fault", "hex padding is no difference");
  assert.equal(diskHealthView(padded, reading("0x10")).state, "healthy");
  assert.equal(diskHealthView({ ...disk, logical_unit_id: "t10.00a" }, reading("t10.0a")).state, "healthy", "opaque IDs stay exact");
  // Item 13: padded hex LUNs whose unpadded digits resemble device nodes or 12-digit placeholders stay valid; 8- and 16-char 01234567 placeholders stay rejected.
  const padDa0 = "0x" + "0".repeat(13) + "da0";
  const padDa1 = "0x" + "0".repeat(13) + "da1";
  const padAda0 = "0x" + "0".repeat(12) + "ada0";
  const padSeq = "0000" + "123456" + "789012";
  const padSeq2 = "0x0000" + "123456" + "789013";
  assert.equal(diskHealthView({ state: "healthy", logical_unit_id: padDa0 }, { available: true, logical_unit_id: "0xda0", health_read_at: 1, smart_health_status: "FAILED" }).state, "fault");
  assert.equal(diskHealthView({ ...disk, logical_unit_id: padDa0 }, reading(padDa1)).state, "healthy");
  assert.equal(diskHealthView({ state: "healthy", logical_unit_id: padAda0 }, { available: true, logical_unit_id: "0xada0", health_read_at: 1, smart_health_status: "FAILED" }).state, "fault");
  assert.equal(diskHealthView({ ...disk, logical_unit_id: padSeq }, reading(padSeq2)).state, "healthy");
  assert.equal(smartDiskId({ serial: "0123" + "4567" }), null);
  assert.equal(smartDiskId({ logical_unit_id: "0123" + "4567" }), null);
  assert.equal(smartDiskId({ logical_unit_id: "0123" + "4567" + "89ab" + "cdef" }), null);
});

function entry(data, unread = []) {
  return { loading: false, data: { available: true, message: null, ...data, unread_fields: unread } };
}

test("the module loads under CommonJS on its own and exports exactly the formatter names", () => {
  delete require.cache[MODULE_PATH];
  const api = require(MODULE_PATH);
  assert.deepEqual(Object.keys(api).sort(), [...NAMES].sort());
  assert.equal(api.ANNUALIZED_MIN_POWER_ON_HOURS, 720);
  for (const name of NAMES.slice(1)) assert.equal(typeof api[name], "function", name);
});

test("in a browser realm the module sets one global and touches nothing else", () => {
  const sandbox = vm.createContext({});
  const before = Object.keys(sandbox).sort();
  vm.runInContext(fs.readFileSync(MODULE_PATH, "utf8"), sandbox);
  assert.deepEqual(Object.keys(sandbox).sort(), [...before, "AppSmartFormatters"].sort());
  assert.deepEqual(Object.keys(sandbox.AppSmartFormatters).sort(), [...NAMES].sort());
});

test("the SMART status names the result and keeps the source's words", () => {
  const api = require(MODULE_PATH);
  const predicted = "FAILURE PREDICTION THRESHOLD EXCEEDED [asc=5d, ascq=0]";
  for (const [status, words, shown] of [
    ["PASSED", undefined, "PASSED"],
    ["OK", undefined, "OK"],
    ["FAILED", undefined, "FAILED"],
    ["FAILED", "FAILED!", "FAILED!"],
    ["FAILED", predicted, `FAILED (${predicted})`],
    ["N/A", undefined, "N/A"],
    ["UNKNOWN!", undefined, "no clear result (UNKNOWN!)"],
    ["STANDBY", undefined, "no clear result (STANDBY)"],
    [null, undefined, "n/a"],
  ]) {
    assert.equal(api.formatSmartHealthStatusValue(entry({ smart_health_status: status, smart_health_words: words })), shown);
  }
});

test("the formatters keep their unread, absent, zero and loading text", () => {
  const api = require(MODULE_PATH);
  assert.equal(api.formatPowerOnValue(entry({ power_on_hours: 48, power_on_days: 2 })), "48 hr (2 d)");
  assert.equal(api.formatPowerOnValue(entry({ power_on_hours: null }, ["power_on_hours"])), "not read");
  assert.equal(api.formatPowerOnValue({ loading: true, data: null }), "Loading...");
  assert.equal(api.formatInterfaceCrcErrorsValue(entry({ interface_crc_errors: 0 })), "0");
  assert.equal(api.formatSmartHealthStatusValue(entry({}, ["smart_health_status"])), "not read");
  assert.equal(api.formatSmartHealthStatusValue(entry({})), "n/a");
  assert.equal(api.computeAnnualizedBytes(null, 8760), null);
  assert.equal(api.computeAnnualizedBytes(0, 8760), 0);
  assert.equal(api.nullableMetricNumber(""), null);
  assert.equal(api.nullableMetricNumber("0"), 0);
  assert.equal(api.nullableMetricNumber(undefined), null);
});

test("app.js defines none of the moved names and takes every one from the module", () => {
  for (const name of NAMES.slice(1)) {
    assert.equal(APP_SOURCE.includes(`function ${name}(`), false, `app.js must not define ${name}`);
  }
  assert.equal(/\bconst ANNUALIZED_MIN_POWER_ON_HOURS\s*=/.test(APP_SOURCE), false);
  const binding = APP_SOURCE.match(/const \{([^}]*)\} = window\.AppSmartFormatters;/);
  assert.ok(binding, "app.js binds the formatter names from window.AppSmartFormatters");
  assert.deepEqual(binding[1].split(",").map((name) => name.trim()).filter(Boolean).sort(), [...NAMES].sort());
  // The binding runs before any other statement of the page script.
  assert.ok(APP_SOURCE.indexOf("window.AppSmartFormatters") < APP_SOURCE.indexOf("const bootstrap ="));
});

test("the main page loads the module before app.js, both deferred", () => {
  const moduleTag = "<script src=\"{{ url_for('static', path='app_smart_formatters.js') }}?v={{ app_version }}\" defer></script>";
  const appTag = "<script src=\"{{ url_for('static', path='app.js') }}?v={{ app_version }}\" defer></script>";
  assert.equal(BASE_TEMPLATE.split(moduleTag).length - 1, 1);
  assert.equal(BASE_TEMPLATE.split(appTag).length - 1, 1);
  assert.ok(BASE_TEMPLATE.indexOf(moduleTag) < BASE_TEMPLATE.indexOf(appTag));
});

test("the latest hovered or selected bay is picked up first and old ones are dropped", async () => {
  const page = vm.createContext({ AbortController, AbortSignal, performance, setTimeout, clearTimeout });
  vm.runInContext(fs.readFileSync(MODULE_PATH, "utf8"), page);
  const started = [], release = [];
  const ask = (bay) => page.AppSmartFormatters.collectSmart({ available: true, refresh_pending: true }, () => {
    started.push(bay);
    return new Promise((resolve) => release.push(() => resolve({ bay })));
  });
  const bays = [];
  for (let bay = 0; bay < 6; bay += 1) bays.push(await ask(bay));
  for (let i = 0; i < 6; i += 1) { await new Promise(setImmediate); release.shift()?.(); }
  assert.deepEqual(started, [0, 5, 4, 3]);
  assert.equal(await bays[1].pickup, undefined, "dropped, so the page asks again later");
  assert.equal((await bays[5].pickup).bay, 5);
});

test("the self-test list shows the result first and its date in local time", () => {
  const api = require("../../app/static/app_smart_formatters.js");
  const slot = { smart_test_overview: "Overview 2026-01-15T12:00+00:00: Extended offline: Completed (@ 88h)" };
  assert.equal(api.formatLastSmartTestValue(slot, null),
    `Extended offline: Completed (@ 88h) (list read ${new Date("2026-01-15T12:00:00Z").toLocaleString()})`);
  assert.equal(api.formatLastSmartTestValue({ smart_test_overview: "not read" }, null), "not read");
  assert.equal(api.formatLastSmartTestValue(slot, { data: { last_test_type: "Short", last_test_status: "Passed" } }), "Short: Passed");
});
