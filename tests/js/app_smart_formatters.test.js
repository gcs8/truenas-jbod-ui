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
  "smartFieldNotRead", "smartNotReadOr", "formatTemperatureValue", "formatLastSmartTestValue", "formatPowerOnValue",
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

test("a refresh that kept the same dated result reports the latest missed read", () => {
  const { mergeSmartReading } = require(MODULE_PATH);
  const old = { available: true, serial: "TEST-A", health_read_at: 1, health_age_ms: 100, smart_health_status: "PASSED" };
  const keptNote = "Latest SMART read: TrueNAS did not answer in time.";
  assert.equal(mergeSmartReading(old, { ...old, retainedHealth: "passed", message: keptNote }).keptNote, keptNote);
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
  const { collectSmart } = require(MODULE_PATH);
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
  assert.equal((await collectSmart({ ...stale }, async () => failed)).smart_health_status, "FAILED", "the selected bay doesn't wait for them");
  release.shift()();
  await new Promise(setImmediate);
  assert.deepEqual(started, [false, false, false], "the third starts with a live signal");
  release.forEach((done) => done());
  assert.equal((await batches[2].summaries[0].summary.pickup).smart_health_status, "FAILED");
  assert.equal((await collectSmart({ ...stale }, () => { throw new Error("no signal"); })).smart_health_status, "PASSED", "a failed pickup keeps the reading");
  const page = new AbortController();
  let running;
  await collectSmart({ ...stale }, async (signal) => { running = signal; page.abort(); return failed; }, page.signal);
  assert.equal(running.aborted, true, "leaving the page's request ends its pickup");
  await collectSmart({ ...stale }, async (signal) => { running = signal; return failed; }, page.signal);
  assert.equal(running.aborted, true);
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
