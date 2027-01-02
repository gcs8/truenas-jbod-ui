"use strict";
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");
const assert = require("node:assert/strict");
const test = require("node:test");
const source = fs.readFileSync(path.resolve(__dirname, "../../admin_service/static/admin.js"), "utf8");
function extract(name) {
  const start = source.search(new RegExp(`^  (?:async )?function ${name}\\(`, "m"));
  assert.ok(start >= 0, name);
  const next = source.slice(start + 3).search(/^  (?:async )?function /m);
  return source.slice(start, next < 0 ? undefined : start + 3 + next);
}
const FETCH_JSON_HELPERS = ["fetchJson", "fetchOrReportStopped", "sessionRemainingMs", "fetchWithTimeout", "requestTimeoutError", "readJsonResponse", "describeApiError", "validatedRequestId", "describeRequestFailure", "isMutatingRequest", "browserIsOffline", "adminRequestError", "classifyTransportFailure", "describeTransportFailure", "classifyResponseFailure", "describeResponseFailure"];
const MUTATION_RESULT_HELPERS = ["requireMutationResult", "isNonEmptyString", "validSystemSaveResult", "validDemoSystemResult", "validProfileSaveResult", "describeMutationFailure", "adminRequestError", "captureAdminEditorOperation", "retireAdminEditorControls", "recordAdminEditorOutcome"];
const SYNTHETIC_REQUEST_ID = "0123456789abcdef0123456789abcdef";
function load(names, bindings = {}) {
  const context = vm.createContext({console, URLSearchParams, setTimeout, clearTimeout, state: {admin: {}}, renderSaveResult(target, detail) {if (target) target.textContent = detail;}, AbortController, DEFAULT_REQUEST_TIMEOUT_MS: 60000, HISTORY_MAINTENANCE_TIMEOUT_MS: 1800000, ...bindings});
  vm.runInContext(names.map(extract).join("\n") + `\nglobalThis.tested = {${names.join(",")}}`, context);
  return context.tested;
}
test("failed history source scan preserves last known rows and marks them unavailable", async () => {
  const state = {orphanedHistory: [{system_id: "removed", total_rows: 4}]};
  await load(["loadOrphanedHistory", "startOrphanedHistoryScan", "runOrphanedHistoryScan"], {state, elements: {}, fetchJson: async () => {throw new Error("offline");}, renderHistoryMaintenance() {}, setBanner() {}}).loadOrphanedHistory();
  assert.equal(state.orphanedHistory.length, 1);
  assert.equal(state.orphanedHistoryError, true);
});
test("adoption with a failed optional rescan preserves stale rows and reports the committed result", async () => {
  const rows = [{system_id: "removed-one", total_rows: 4}];
  const current = {id: "current", label: "Current system"};
  const state = {orphanedHistory: rows, systems: [current], selectedHistoryAdoptSourceId: "removed-one"};
  const elements = {historyAdoptButton: {}, historyAdoptSourceSelect: {value: "removed-one"}, historyAdoptTargetSelect: {value: "current"}, historyAdoptResult: {}};
  const banners = [];
  let requests = 0;
  const handlers = load(["adoptRemovedSystemHistory", "renderHistoryMaintenance", "loadOrphanedHistory", "startOrphanedHistoryScan", "runOrphanedHistoryScan"], {
    state, elements, confirmActionDialog: async () => true,
    getSystemById: () => current, escapeHtml: (text) => text,
    fetchJson: async (url) => {
      requests++;
      return url.endsWith("/adopt-removed-system")
        ? {ok: true, summary: {total_rows: 4}, detail: "History adopted.", warning: "Unable to refresh removed-system history. Refresh the history source list before another adoption."}
        : {ok: true, orphaned_systems: []};
    },
    setBanner(text, kind) {banners.push({text, kind});},
  });
  await handlers.adoptRemovedSystemHistory();
  assert.equal(requests, 1, "never retry the adoption or launch an unbounded rescan");
  assert.equal(state.orphanedHistory, rows, "a missing summary is not an empty list");
  assert.equal(state.orphanedHistoryError, true);
  assert.equal(elements.historyAdoptButton.disabled, true);
  assert.match(elements.historyAdoptResult.textContent, /History adopted/);
  assert.match(elements.historyAdoptResult.textContent, /Refresh the history source list/);
  assert.doesNotMatch(elements.historyAdoptResult.textContent, /adoption failed/i);
  assert.match(banners[0].text, /Adopted saved history/);
  assert.match(banners[0].text, /Refresh the history source list/);
  assert.equal(banners[0].kind, "info");
  await handlers.loadOrphanedHistory({fresh: true});
  assert.equal(requests, 2, "an explicit refresh performs only a GET scan");
  assert.equal(state.orphanedHistory.length, 0);
  assert.equal(state.orphanedHistoryError, false);
  assert.match(elements.historyAdoptResult.textContent, /No orphaned history rows/);
});
test("adoption with a successful empty rescan replaces stale rows and clears scan failure", async () => {
  const state = {orphanedHistory: [{system_id: "removed-one", total_rows: 4}], orphanedHistoryError: true, selectedHistoryAdoptSourceId: "removed-one"};
  const elements = {historyAdoptResult: {}};
  await load(["adoptRemovedSystemHistory"], {
    state, elements, confirmActionDialog: async () => true,
    getSystemById: () => ({id: "current", label: "Current system"}),
    fetchJson: async () => ({ok: true, summary: {total_rows: 4}, orphaned_systems: []}),
    renderHistoryMaintenance() {}, setBanner() {},
  }).adoptRemovedSystemHistory();
  assert.equal(state.orphanedHistory.length, 0);
  assert.equal(state.orphanedHistoryError, false);
  assert.equal(state.selectedHistoryAdoptSourceId, "");
});
test("counting is not empty history or a purge proof; one read-only retry refreshes the controls", async () => {
  const state = {orphanedHistory: [], systems: [{id: "current"}]};
  const elements = {historyAdoptButton: {}, historyAdoptSourceSelect: {}, historyAdoptResult: {}, historyPurgeOrphanedButton: {}};
  let retry, calls = 0;
  const api = load(["loadOrphanedHistory", "startOrphanedHistoryScan", "runOrphanedHistoryScan", "renderHistoryMaintenance"], {
    state, elements, escapeHtml: String, setBanner() {}, setTimeout(fn) { retry = fn; return 1; },
    fetchJson: async () => ++calls === 1 ? {status: "counting", elapsed_seconds: 12} : {orphaned_systems: [{system_id: "removed", total_rows: 4}]},
  });
  await api.loadOrphanedHistory();
  assert.match(elements.historyAdoptResult.textContent, /still counting.*12/i);
  assert.doesNotMatch(elements.historyAdoptSourceSelect.innerHTML, /no removed-system/i);
  assert.equal(elements.historyPurgeOrphanedButton.disabled, true);
  assert.equal(elements.historyAdoptButton.disabled, true);
  assert.equal(typeof retry, "function");
  await retry();
  assert.equal(calls, 2);
  assert.equal(elements.historyPurgeOrphanedButton.disabled, false);
  assert.equal(elements.historyAdoptButton.disabled, false);
});
test("empty purge preview disables deletion without asking for confirmation", async () => {
  const elements = {historyPurgeOrphanedButton: {}, historyPurgeOrphanedResult: {}};
  let confirms = 0;
  await load(["purgeOrphanedHistory"], {state: {}, elements, fetchJson: async () => ({orphaned_systems: [], purge_preview_token: "proof"}), confirmActionDialog: async () => {confirms++; return true;}, setBanner() {}}).purgeOrphanedHistory();
  assert.equal(confirms, 0); assert.equal(elements.historyPurgeOrphanedButton.disabled, true);
});
test("orphaned-history preview, purge and adopt scans use the long history maintenance timeout", async () => {
  const constant = source.match(/^  const HISTORY_MAINTENANCE_TIMEOUT_MS = (.+);$/m);
  assert.ok(constant, "HISTORY_MAINTENANCE_TIMEOUT_MS must exist");
  const timeoutMs = vm.runInNewContext(constant[1]);
  assert.ok(timeoutMs >= 10 * 60 * 1000, "a history scan can take minutes");
  const calls = [];
  const fetchJson = async (url, options = {}) => {
    calls.push({url, method: options.method || "GET", timeoutMs: options.timeoutMs});
    return url.endsWith("/purge-orphaned")
      ? {ok: true, detail: "done", summary: {total_rows: 4}}
      : {orphaned_systems: [{system_id: "removed-one", total_rows: 4}], purge_preview_token: "proof"};
  };
  const elements = {historyPurgeOrphanedButton: {}, historyPurgeOrphanedResult: {}};
  await load(["purgeOrphanedHistory"], {state: {}, elements, fetchJson, confirmActionDialog: async () => true, loadOrphanedHistory: async () => {}, setBanner() {}, HISTORY_MAINTENANCE_TIMEOUT_MS: timeoutMs}).purgeOrphanedHistory();
  await load(["loadOrphanedHistory", "startOrphanedHistoryScan", "runOrphanedHistoryScan"], {state: {}, elements: {}, fetchJson, renderHistoryMaintenance() {}, setBanner() {}, HISTORY_MAINTENANCE_TIMEOUT_MS: timeoutMs}).loadOrphanedHistory();
  assert.deepEqual(calls.map((call) => `${call.method} ${call.url}`), [
    "GET /api/admin/history/orphaned?wait_for_preview=true", "POST /api/admin/history/purge-orphaned", "GET /api/admin/history/orphaned",
  ]);
  for (const call of calls) assert.equal(call.timeoutMs, timeoutMs, `${call.method} ${call.url}`);
});
test("purge leaves the button disabled when the fresh rescan finds nothing left", async () => {
  const state = {orphanedHistory: [{system_id: "removed-one", total_rows: 4}]};
  const elements = {historyPurgeOrphanedButton: {}, historyPurgeOrphanedResult: {}};
  const fetchJson = async (url) => url.endsWith("/purge-orphaned")
    ? {ok: true, detail: "Purged.", summary: {total_rows: 4}}
    : {orphaned_systems: [{system_id: "removed-one", total_rows: 4}], purge_preview_token: "proof"};
  const loadOrphanedHistory = async () => { state.orphanedHistory = []; state.orphanedHistoryError = false; };
  await load(["purgeOrphanedHistory"], {state, elements, fetchJson, confirmActionDialog: async () => true, loadOrphanedHistory, setBanner() {}, HISTORY_MAINTENANCE_TIMEOUT_MS: 1}).purgeOrphanedHistory();
  assert.equal(elements.historyPurgeOrphanedButton.disabled, true);
  assert.equal(elements.historyPurgeOrphanedResult.textContent, "Purged.");
});
test("purge re-enables the button when rows remain or the rescan failed", async () => {
  for (const [remaining, rescanError] of [[[{system_id: "other", total_rows: 2}], false], [[], true]]) {
    const state = {};
    const elements = {historyPurgeOrphanedButton: {}, historyPurgeOrphanedResult: {}};
    const fetchJson = async (url) => url.endsWith("/purge-orphaned")
      ? {ok: true, detail: "Purged.", summary: {total_rows: 4}}
      : {orphaned_systems: [{system_id: "removed-one", total_rows: 4}], purge_preview_token: "proof"};
    const loadOrphanedHistory = async () => { state.orphanedHistory = remaining; state.orphanedHistoryError = rescanError; };
    await load(["purgeOrphanedHistory"], {state, elements, fetchJson, confirmActionDialog: async () => true, loadOrphanedHistory, setBanner() {}, HISTORY_MAINTENANCE_TIMEOUT_MS: 1}).purgeOrphanedHistory();
    assert.equal(elements.historyPurgeOrphanedButton.disabled, false, JSON.stringify({remaining, rescanError}));
  }
});
test("a purge whose outcome is unknown is not reported as failed", async () => {
  const elements = {historyPurgeOrphanedButton: {}, historyPurgeOrphanedResult: {}};
  let banner = "";
  const fetchJson = async (url) => {
    if (!url.endsWith("/purge-orphaned")) return {orphaned_systems: [{system_id: "removed-one", total_rows: 4}], purge_preview_token: "proof"};
    const error = new Error("Timed out after 30 minutes. The change may or may not have been applied; re-check the current state before retrying.");
    error.adminOutcome = "unknown";
    throw error;
  };
  await load(["purgeOrphanedHistory"], {state: {}, elements, fetchJson, confirmActionDialog: async () => true, loadOrphanedHistory: async () => {}, setBanner(text) { banner = text; }, HISTORY_MAINTENANCE_TIMEOUT_MS: 1}).purgeOrphanedHistory();
  assert.doesNotMatch(elements.historyPurgeOrphanedResult.textContent, /failed/i);
  assert.match(elements.historyPurgeOrphanedResult.textContent, /outcome is unknown/i);
  assert.match(elements.historyPurgeOrphanedResult.textContent, /may or may not have been applied/);
  assert.doesNotMatch(banner, /failed/i);
});
test("incomplete state object cannot clear saved lists", async () => {
  const state = {systems: [{id: "keep"}], profiles: [{id: "keep-profile"}]};
  let message;
  await load(["runRefreshState"], {state, elements: {}, fetchJson: async () => ({}), setBanner(text) {message = text;}}).runRefreshState();
  assert.equal(state.systems[0]?.id, "keep"); assert.equal(state.profiles[0]?.id, "keep-profile");
  assert.match(message, /Invalid admin state response/);
});
test("incomplete timing save cannot report success", async () => {
  const state = {runtimeBehavior: {fields: [{key: "interval", value: 15}]}};
  const banners = [];
  await load(["saveRuntimeBehaviorSettings"], {state, elements: {runtimeBehaviorSaveButton: {}}, collectRuntimeBehaviorValues: () => ({interval: "99"}), fetchJson: async () => ({}), renderRuntimeBehaviorSettings() {}, renderRuntimeCards() {}, setBanner(text, kind) {banners.push(kind);}}).saveRuntimeBehaviorSettings();
  assert.deepEqual(banners, ["warning"]);
});
// These integer keys and boolean ownership flags are emitted by
// app.config.runtime_behavior_settings_payload, including env-owned fields.
const timingKeys = ["refresh_interval_seconds", "snapshot_cache_ttl_seconds", "source_bundle_cache_ttl_seconds", "smart_cache_ttl_seconds", "sg_ses_device_cache_ttl_seconds"];
function timingFields() {
  return timingKeys.map((key, index) => ({key, value: index ? 0 : 30, writable: index !== 4}));
}
test("a timing edit leaves untouched addresses and their warnings alone", () => {
  const inputs = [
    {dataset: {runtimeBehaviorKey: timingKeys[0]}, value: "45"},
    {dataset: {runtimeBehaviorKey: "admin.service_url"}, type: "url", defaultValue: "", value: ""},
    {dataset: {runtimeBehaviorKey: "admin.public_url"}, type: "text", defaultValue: "https://admin.example.test", value: "https://admin.example.test"},
  ];
  const state = {configurationWarnings: [{code: "admin_address", key: "admin.service_url"}]};
  const elements = {runtimeBehaviorFields: {querySelectorAll: () => inputs}};
  const {collectRuntimeBehaviorValues} = load(["collectRuntimeBehaviorValues"], {state, elements});
  assert.deepEqual({...collectRuntimeBehaviorValues()}, {[timingKeys[0]]: "45"});
  inputs[2].value = "";
  assert.equal(collectRuntimeBehaviorValues()["admin.public_url"], "");
});

test("an ignored address offers its removal, and only a ticked box sends the blank", () => {
  const input = {dataset: {runtimeBehaviorKey: "admin.service_url"}, type: "url", defaultValue: "", value: ""};
  let html = "", ticked = false;
  const holder = {querySelectorAll: () => [input], set innerHTML(value) {html = value;},
    querySelector: (selector) => ticked && (selector === "[data-remove-address]:checked" || selector === '[data-remove-address="admin.service_url"]:checked') ? {} : null};
  const field = {key: "admin.service_url", label: "Admin service address", type: "url", value: "", writable: true};
  const state = {runtimeBehavior: {fields: [field]}, configurationWarnings: [{code: "admin_address", key: "admin.service_url"}]};
  const api = load(["collectRuntimeBehaviorValues", "hasUnsavedRuntimeBehaviorChanges", "renderRuntimeBehaviorSettings"], {state, elements: {runtimeBehaviorFields: holder, runtimeBehaviorDetail: {}},
    escapeHtml: String, runtimeBehaviorOwnerLabel: () => ""});
  api.renderRuntimeBehaviorSettings();
  assert.match(html, /data-remove-address="admin\.service_url"/);
  assert.deepEqual({...api.collectRuntimeBehaviorValues()}, {});
  ticked = true;
  assert.deepEqual({...api.collectRuntimeBehaviorValues()}, {"admin.service_url": ""});
  html = "";
  api.renderRuntimeBehaviorSettings();
  assert.equal(html, "", "an unrelated refresh keeps the tick");
  state.configurationWarnings = [];
  api.renderRuntimeBehaviorSettings({discardDraft: true});
  assert.doesNotMatch(html, /data-remove-address/);
});

test("saving a removal clears its box and lets the form refresh again", async () => {
  const keys = ["admin.service_url", "admin.public_url"];
  const inputs = keys.map((key) => ({dataset: {runtimeBehaviorKey: key}, type: "url", defaultValue: "", value: ""}));
  let boxes = keys.map((key, index) => ({dataset: {removeAddress: key}, checked: index === 0})), html = "";
  const holder = {
    querySelectorAll: (selector) => selector.includes("remove-address") ? boxes.filter((box) => box.checked) : inputs,
    querySelector: (selector) => boxes.find((box) => box.checked && (selector.startsWith("[data-remove-address]") || selector.includes(`"${box.dataset.removeAddress}"`))) || null,
    set innerHTML(value) {html = value; boxes = keys.filter((key) => value.includes(`data-remove-address="${key}"`)).map((key) => ({dataset: {removeAddress: key}, checked: false}));},
  };
  const fields = keys.map((key) => ({key, label: key, type: "url", value: "", writable: true}));
  const state = {runtimeBehavior: {fields}, runtimeBehaviorBaseline: fields, configurationWarnings: keys.map((key) => ({code: "admin_address", key}))};
  const posts = [];
  const api = load(["saveRuntimeBehaviorSettings", "collectRuntimeBehaviorValues", "hasUnsavedRuntimeBehaviorChanges", "renderRuntimeBehaviorSettings"], {state,
    elements: {runtimeBehaviorFields: holder, runtimeBehaviorDetail: {}, runtimeBehaviorSaveButton: {}},
    fetchJson: async (_url, {body}) => {posts.push(JSON.parse(body).values); return {runtime_behavior: {fields: fields.map((field) => ({...field}))}};},
    escapeHtml: String, runtimeBehaviorOwnerLabel: () => "", renderConfigurationWarnings() {}, renderRuntimeCards() {}, setBanner() {},
  });
  await api.saveRuntimeBehaviorSettings();
  assert.deepEqual(boxes.map((box) => [box.dataset.removeAddress, box.checked]), [["admin.public_url", false]]);
  assert.match(html, /admin\.public_url/);
  await api.saveRuntimeBehaviorSettings();
  assert.deepEqual(posts, [{"admin.service_url": ""}, {}], "the removal is sent once");
});

test("an address edit is compared with the last save, not with the first drawing of the form", () => {
  const input = {dataset: {runtimeBehaviorKey: "admin.public_url"}, defaultValue: "", value: ""};
  const state = {runtimeBehaviorBaseline: [{key: "admin.public_url", value: "https://admin.example.test"}]};
  const {collectRuntimeBehaviorValues} = load(["collectRuntimeBehaviorValues"], {state, elements: {runtimeBehaviorFields: {querySelectorAll: () => [input]}}});
  assert.deepEqual({...collectRuntimeBehaviorValues()}, {"admin.public_url": ""}, "cleared again after a save");
  input.value = "https://admin.example.test";
  assert.deepEqual({...collectRuntimeBehaviorValues()}, {});
});

async function timingSaveProbe(response) {
  const original = {fields: timingFields()};
  const runtime = {containers: ["keep"]};
  const state = {runtimeBehavior: original, runtime, runtimeBehaviorBaseline: original.fields};
  const input = {value: "99", dataset: {runtimeBehaviorKey: timingKeys[0]}};
  let renders = 0, posts = 0;
  const holder = {querySelectorAll: () => [input], set innerHTML(_value) {renders++;}};
  const elements = {runtimeBehaviorFields: holder, runtimeBehaviorDetail: {}, runtimeBehaviorSaveButton: {}, runtimeBehaviorResult: {}};
  const banners = [];
  const api = load(["saveRuntimeBehaviorSettings", "collectRuntimeBehaviorValues", "hasUnsavedRuntimeBehaviorChanges", "renderRuntimeBehaviorSettings", ...FETCH_JSON_HELPERS], {
    state, elements, fetch: async () => {posts++; if (response instanceof Error) throw response; return {ok: true, status: 200, ...response};},
    setBanner(text, kind) {banners.push({text, kind});}, renderRuntimeCards() {}, escapeHtml: String, runtimeBehaviorOwnerLabel: () => "",
  });
  await api.saveRuntimeBehaviorSettings();
  return {state, original, runtime, input, elements, banners, posts, renders};
}
function assertUnknownTimingSave(probe) {
  assert.equal(probe.state.runtimeBehavior, probe.original);
  assert.equal(probe.state.runtimeBehaviorBaseline, probe.original.fields);
  assert.equal(probe.state.runtime, probe.runtime);
  assert.equal(probe.input.value, "99");
  assert.equal(probe.renders, 0);
  assert.equal(probe.posts, 1);
  assert.equal(probe.elements.runtimeBehaviorSaveButton.disabled, false);
  assert.equal(probe.banners[0].kind, "warning");
  assert.match(probe.banners[0].text, /outcome is unknown/i);
  assert.match(probe.banners[0].text, /may already have been saved/i);
  assert.match(probe.banners[0].text, /check.*saved.*before/i);
  assert.doesNotMatch(probe.banners[0].text, /retry|save failed/i);
  assert.equal(probe.elements.runtimeBehaviorResult.textContent, probe.banners[0].text);
}
for (const [name, fields] of [
  ["empty", []], ["null entry", [null]], ["scalar entry", [5]],
  ["missing key", timingFields().map(({key, ...field}) => field)],
  ["missing field", timingFields().slice(1)],
  ["unknown key", timingFields().map(field => ({...field, key: "unknown"}))],
  ["duplicate key", timingFields().map(field => ({...field, key: timingKeys[0]}))],
  ["missing value", timingFields().map(({value, ...field}) => field)],
  ...[null, "30", false, {}, 1.5].map(value => [`invalid value ${JSON.stringify(value)}`, timingFields().map(field => ({...field, value}))]),
  ["invalid writable", timingFields().map(field => ({...field, writable: "false"}))],
]) {
  test(`timing save rejects ${name} fields without replacing state`, async () => {
    assertUnknownTimingSave(await timingSaveProbe({json: async () => ({ok: true, runtime_behavior: {fields}, runtime: {}})}));
  });
}
for (const [name, response] of [
  ["lost response", new Error("Failed to fetch")],
  ["HTML response", {headers: {get: () => SYNTHETIC_REQUEST_ID}, json: async () => {throw new SyntaxError("private raw body");}}],
  ["empty object", {json: async () => ({})}],
  ["missing behavior", {json: async () => ({ok: true})}],
  ["server error after possible write", {ok: false, status: 500, json: async () => ({detail: "internal failure"})}],
]) {
  test(`timing save reports unknown outcome for ${name}`, async () => {
    const probe = await timingSaveProbe(response);
    assertUnknownTimingSave(probe);
    assert.doesNotMatch(probe.banners[0].text, /private raw body/);
    if (name === "HTML response") assert.ok(probe.banners[0].text.includes(SYNTHETIC_REQUEST_ID));
  });
}
for (const status of [400, 422]) {
  test(`timing save distinguishes definite HTTP ${status} validation refusal`, async () => {
    const probe = await timingSaveProbe({ok: false, status, json: async () => ({detail: "Must be a whole number"})});
    assert.equal(probe.state.runtimeBehavior, probe.original);
    assert.equal(probe.input.value, "99");
    assert.equal(probe.renders, 0);
    assert.equal(probe.banners[0].kind, "error");
    assert.match(probe.banners[0].text, /rejected.*Must be a whole number/);
    assert.doesNotMatch(probe.banners[0].text, /unknown/);
  });
}
test("timing save accepts complete reordered integer fields including zero and env ownership", async () => {
  const fields = timingFields().reverse();
  // Effective config/env settings are ints, not bounded by the admin write limits.
  fields[0].value = -1;
  const behavior = {fields};
  const probe = await timingSaveProbe({json: async () => ({ok: true, runtime_behavior: behavior})});
  assert.equal(probe.state.runtimeBehavior, behavior);
  assert.equal(probe.banners[0].kind, "success");
});
function controls() {
  const elements = {backupExportButton: {}, debugExportButton: {}, backupImportButton: {}};
  for (const prefix of ["backupExport", "backupImport", "debugExport"]) {
    elements[prefix + "StopToggle"] = {checked: false};
    elements[prefix + "RestartToggle"] = {checked: true};
  }
  return {elements, state: {selectedDebugPaths: ["history"], selectedBackupPaths: ["config"], backupDefaults: {}, operationPromises: {}}, syncSingleBundleControls() {}, getDebugExportPolicy: () => ({allowed: true}), getBackupExportPolicy: () => ({allowed: true})};
}
test("restart preference survives stop toggles, including explicit opt-out", () => {
  const bindings = controls();
  const {syncBackupControls} = load(["syncBackupControls"], bindings);
  for (const prefix of ["backupExport", "backupImport", "debugExport"]) {
    const stop = bindings.elements[prefix + "StopToggle"], restart = bindings.elements[prefix + "RestartToggle"];
    syncBackupControls(); assert.equal(restart.checked, true); assert.equal(restart.disabled, true);
    stop.checked = true; syncBackupControls(); assert.equal(restart.checked, true);
    restart.checked = false; stop.checked = false; syncBackupControls(); stop.checked = true; syncBackupControls();
    assert.equal(restart.checked, false);
  }
});
test("JSON responses reject HTML, empty, null, array and scalar without exposing body", async () => {
  for (const value of [undefined, null, [], {}, "secret html", 5, false]) {
    const {fetchJson} = load([...FETCH_JSON_HELPERS], {fetch: async () => ({ok: true, status: 200, headers: {get: () => SYNTHETIC_REQUEST_ID}, json: async () => {if (value === undefined) throw new SyntaxError("secret html"); return value;}})});
    await assert.rejects(fetchJson("/synthetic"), error => /Invalid JSON response/.test(error.message) && !/secret html/.test(error.message) && error.message.includes(SYNTHETIC_REQUEST_ID));
  }
  const {fetchJson} = load([...FETCH_JSON_HELPERS], {fetch: async () => ({ok: true, json: async () => ({ok: true})})});
  assert.equal((await fetchJson("/synthetic")).ok, true);
});
test("demo creation ignores loaded editor ID and avoids both ID namespaces", async () => {
  let body;
  const state = {systems: [{id: "demo-builder-lab"}, {id: "real-system"}], profiles: [{id: "demo-builder-lab-2-chassis"}]};
  await load(["createDemoSystem", ...MUTATION_RESULT_HELPERS], {state, elements: {setupSystemId: {value: "real-system"}, setupSystemLabel: {value: "Keep original"}}, fetchJson: async (_url, options) => {body = JSON.parse(options.body); return {ok: true, system: {id: body.system_id, label: "Demo Builder Lab"}, systems: [], profile: {id: `${body.system_id}-chassis`}, profiles: []};}, refreshState: async () => {}, getSystemById: () => null, renderAll() {}, setBanner() {}}).createDemoSystem();
  assert.equal(body.system_id, "demo-builder-lab-3"); assert.equal(body.replace_existing, false); assert.notEqual(body.label, "Keep original");
});
// #1042: a delayed demo completion must not replace a newer setup draft.
function demoProbe() {
  const posts = [], refreshes = [], banners = [], loads = [];
  const later = () => {let resolve; const promise = new Promise((yes) => {resolve = yes;}); return {promise, resolve};};
  const elements = {setupResult: {textContent: ""}, setupCreateDemoButton: {}, setupSystemLabel: {value: "System A"}};
  const state = {systems: [{id: "system-a", label: "System A"}, {id: "system-b", label: "System B"}], profiles: [],
    setupEditorGeneration: 1, setupDraftRevision: 0, setupDirty: false, loadedSystemId: "system-a", selectedExistingSystemId: "system-a"};
  const api = load(["createDemoSystem", ...MUTATION_RESULT_HELPERS], {
    state, elements,
    fetchJson: () => {const d = later(); posts.push(d); return d.promise;},
    refreshState: () => {const d = later(); refreshes.push(d); return d.promise;},
    getSystemById: (id) => state.systems.find((system) => system.id === id) || null,
    loadSystemIntoForm(system) {
      loads.push(system.id);
      state.setupEditorGeneration++; state.setupDirty = false;
      state.loadedSystemId = system.id; state.selectedExistingSystemId = system.id;
      elements.setupSystemLabel.value = system.label;
    },
    renderAll() {}, setBanner(text, kind) {banners.push({text, kind});},
  });
  const created = {ok: true, system: {id: "demo-builder-lab", label: "Demo Builder Lab"}, systems: [], profile: {id: "demo-builder-lab-chassis"}, profiles: [], detail: "Demo builder system created."};
  async function flush() {for (let i = 0; i < 12; i++) await Promise.resolve();}
  async function finishPost() {posts[0].resolve(created); await flush();}
  async function finishReadback() {state.systems = [...state.systems, created.system]; refreshes[0].resolve(true); await flush();}
  function change(mode) {
    if (mode === "A-B") {state.setupEditorGeneration++; state.loadedSystemId = "system-b"; state.selectedExistingSystemId = "system-b";}
    if (mode === "A-B-A") {state.setupEditorGeneration += 2; state.loadedSystemId = "system-a"; state.selectedExistingSystemId = "system-a";}
    state.setupDraftRevision++; state.setupDirty = true;
    elements.setupSystemLabel.value = "Newer unsaved label";
    if (mode !== "later edit") elements.setupResult.textContent = "Newer visit";
  }
  const snapshot = () => JSON.stringify([state.setupEditorGeneration, state.setupDraftRevision, state.setupDirty,
    state.loadedSystemId, state.selectedExistingSystemId, elements.setupSystemLabel.value]);
  return {api, state, elements, banners, loads, posts, refreshes, finishPost, finishReadback, change, snapshot};
}
for (const phase of ["POST", "readback"]) {
  for (const mode of ["later edit", "A-B", "A-B-A"]) {
    test(`demo creation keeps a newer draft after ${mode} during ${phase}`, async () => {
      const probe = demoProbe();
      const run = probe.api.createDemoSystem();
      if (phase === "POST") probe.change(mode);
      await probe.finishPost();
      if (phase === "readback") probe.change(mode);
      const before = probe.snapshot();
      const resultBefore = probe.elements.setupResult.textContent;
      await probe.finishReadback(); await run;
      assert.deepEqual(probe.loads, [], "created demo must not replace the newer draft");
      assert.equal(probe.snapshot(), before, "label, dirty flag, revision and navigation retained");
      assert.equal(probe.refreshes.length, 1, "saved-system catalog still refreshes");
      assert.equal(probe.posts.length, 1);
      if (mode === "later edit") {
        assert.match(probe.elements.setupResult.textContent, /Demo builder system created/);
        assert.match(probe.elements.setupResult.textContent, /kept/);
      } else {
        assert.equal(probe.elements.setupResult.textContent, resultBefore, "a newer visit keeps its own result line");
      }
      assert.equal(probe.banners.at(-1).kind, "success");
      assert.match(probe.banners.at(-1).text, /Demo Builder Lab/);
    });
  }
}
test("demo creation still opens the created system when the originating draft is unchanged", async () => {
  const probe = demoProbe();
  const run = probe.api.createDemoSystem();
  await probe.finishPost(); await probe.finishReadback(); await run;
  assert.deepEqual(probe.loads, ["demo-builder-lab"]);
  assert.equal(probe.state.loadedSystemId, "demo-builder-lab");
  assert.equal(probe.state.setupDirty, false);
  assert.equal(probe.elements.setupResult.textContent, "Demo builder system created.");
  assert.equal(probe.banners.at(-1).kind, "success");
});
// #1043: adoption uses the maintenance deadline and keeps an unknown outcome unknown.
function adoptionProbe(fetchJson, bindings = {}) {
  const rows = [{system_id: "removed-one", total_rows: 4}];
  const state = {admin: {}, orphanedHistory: rows, systems: [{id: "current", label: "Current system"}], selectedHistoryAdoptSourceId: "removed-one"};
  const select = (value) => ({value, innerHTML: "", disabled: false});
  const elements = {historyAdoptButton: {disabled: false}, historyAdoptSourceSelect: select("removed-one"), historyAdoptTargetSelect: select("current"), historyAdoptResult: {textContent: ""}};
  const banners = [];
  const handlers = load(["adoptRemovedSystemHistory", "renderHistoryMaintenance", "loadOrphanedHistory", "startOrphanedHistoryScan", "runOrphanedHistoryScan", ...bindings.names || []], {
    state, elements, confirmActionDialog: () => true,
    getSystemById: (id) => state.systems.find((system) => system.id === id) || null, escapeHtml: (text) => text,
    fetchJson, setBanner(text, kind) {banners.push({text, kind});}, SERVER_REQUEST_ID_PATTERN: /^[0-9a-f]{32}$/,
    ...bindings.extra,
  });
  return {handlers, state, elements, banners, rows};
}
test("history adoption POST uses the history maintenance deadline", async () => {
  const calls = [];
  const probe = adoptionProbe(async (url, options = {}) => {
    calls.push({url, method: options.method || "GET", timeoutMs: options.timeoutMs});
    return {ok: true, summary: {total_rows: 4}, detail: "History adopted.", orphaned_systems: []};
  }, {extra: {HISTORY_MAINTENANCE_TIMEOUT_MS: 1234567}});
  await probe.handlers.adoptRemovedSystemHistory();
  assert.deepEqual(calls, [{url: "/api/admin/history/adopt-removed-system", method: "POST", timeoutMs: 1234567}]);
});
for (const [label, fetchFor] of [
  ["deadline expiry", () => () => new Promise(() => {})],
  ["dispatched transport failure", () => async () => {throw new TypeError("synthetic socket reset");}],
]) {
  test(`history adoption ${label} is reported as an unknown outcome until readback`, async () => {
    let posts = 0;
    let transport = fetchFor();
    const probe = adoptionProbe(null, {names: FETCH_JSON_HELPERS, extra: {
      HISTORY_MAINTENANCE_TIMEOUT_MS: 5,
      fetch: (url, options) => {if (options?.method === "POST") posts++; return transport(url, options);},
    }});
    await probe.handlers.adoptRemovedSystemHistory();
    assert.equal(posts, 1, "never retry the adoption");
    const text = probe.elements.historyAdoptResult.textContent;
    assert.doesNotMatch(text, /adoption failed/i);
    assert.match(text, /outcome is unknown/i);
    assert.match(text, /Refresh the history source list/);
    assert.doesNotMatch(probe.banners.at(-1).text, /failed/i);
    assert.equal(probe.banners.at(-1).kind, "warning");
    assert.equal(probe.elements.historyAdoptButton.disabled, true, "Adopt stays disabled until readback");
    assert.equal(probe.state.orphanedHistory, probe.rows, "last-known rows stay visible");
    probe.handlers.renderHistoryMaintenance();
    assert.equal(probe.elements.historyAdoptButton.disabled, true, "a later render keeps the unknown result");
    // An explicit readback (GET scan) establishes the current state and re-enables Adopt.
    transport = async () => ({ok: true, status: 200, headers: {get: () => ""}, json: async () => ({orphaned_systems: [{system_id: "removed-two", total_rows: 2}]})});
    await probe.handlers.loadOrphanedHistory({fresh: true});
    assert.equal(posts, 1);
    assert.equal(probe.state.orphanedHistoryError, false);
    assert.equal(probe.elements.historyAdoptButton.disabled, false);
  });
}
test("confirmed adoption refusals and undispatched requests still report failure and re-enable Adopt", async () => {
  for (const [outcome, status] of [["validation", 400], ["transport", undefined]]) {
    const probe = adoptionProbe(async () => {
      const error = new Error(outcome === "validation" ? "Target already owns history." : "Admin could not be reached, so nothing was changed.");
      error.adminOutcome = outcome; error.outcomeUnknown = false; error.status = status;
      throw error;
    });
    await probe.handlers.adoptRemovedSystemHistory();
    assert.match(probe.elements.historyAdoptResult.textContent, /^History adoption failed: /, outcome);
    assert.equal(probe.banners.at(-1).kind, "error");
    assert.equal(probe.elements.historyAdoptButton.disabled, false, outcome);
    assert.notEqual(probe.state.orphanedHistoryError, true, outcome);
  }
});
test("a render during a pending adoption keeps Adopt disabled", async () => {
  let finish;
  const probe = adoptionProbe(() => new Promise((resolve) => {finish = resolve;}));
  const run = probe.handlers.adoptRemovedSystemHistory();
  await Promise.resolve(); await Promise.resolve();
  probe.handlers.renderHistoryMaintenance();
  assert.equal(probe.elements.historyAdoptButton.disabled, true);
  assert.equal(probe.elements.historyAdoptSourceSelect.disabled, true);
  assert.equal(probe.elements.historyAdoptTargetSelect.disabled, true);
  finish({ok: true, summary: {total_rows: 4}, detail: "History adopted.", orphaned_systems: [{system_id: "removed-two", total_rows: 2}]});
  await run;
  assert.equal(probe.elements.historyAdoptButton.disabled, false);
  assert.match(probe.elements.historyAdoptResult.textContent, /History adopted/);
});
test("purge cancel sends no delete and confirmation names exact preview", async () => {
  let posts = 0, message = "";
  const elements = {historyPurgeOrphanedButton: {}, historyPurgeOrphanedResult: {}};
  await load(["purgeOrphanedHistory"], {state: {}, elements, confirmActionDialog: async (_title, text) => {message = text; return false;}, fetchJson: async (_url, options) => {if (options?.method === "POST") posts++; return {orphaned_systems: [{system_id: "removed-one", total_rows: 4}], purge_preview_token: "proof"};}, loadOrphanedHistory: async () => {}, setBanner() {}}).purgeOrphanedHistory();
  assert.equal(posts, 0); assert.match(message, /removed-one/); assert.match(message, /4/); assert.match(message, /irreversible/i);
});
test("timing drafts and existing input survive failed save and refresh", async () => {
  const field = {value: "99", dataset: {runtimeBehaviorKey: "interval"}};
  let renders = 0;
  const holder = {querySelectorAll: () => [field], set innerHTML(value) {renders++; field.value = value.match(/value="([^"]*)"/)[1];}};
  const state = {runtimeBehavior: {fields: [{key: "interval", value: 15, writable: true}]}};
  let fail = true; const sent = [];
  const api = load(["saveRuntimeBehaviorSettings", "collectRuntimeBehaviorValues", "hasUnsavedRuntimeBehaviorChanges", "renderRuntimeBehaviorSettings"], {state, elements: {runtimeBehaviorFields: holder, runtimeBehaviorDetail: {}, runtimeBehaviorSaveButton: {}}, fetchJson: async (_url, options) => {sent.push(JSON.parse(options.body)); if (fail) throw new Error("temporary network failure"); return {runtime_behavior: {fields: [{key: "interval", value: 99, writable: true}]}};}, setBanner() {}, escapeHtml: String, runtimeBehaviorOwnerLabel: () => "", renderRuntimeCards() {}});
  await api.saveRuntimeBehaviorSettings(); api.renderRuntimeBehaviorSettings();
  assert.equal(field.value, "99"); assert.equal(renders, 0);
  fail = false; await api.saveRuntimeBehaviorSettings(); assert.deepEqual(sent[0], sent[1]); assert.equal(state.runtimeBehavior.fields[0].value, 99);
});
test("duplicate restore calls share one file read and pending operation", async () => {
  let arrayBufferCalls = 0, reject;
  const requests = [];
  const file = {name: "synthetic.zip", arrayBuffer() {arrayBufferCalls++; throw new Error("arrayBuffer() must not be called");}};
  const bindings = controls();
  Object.assign(bindings, {
    readSelectedImportFile: () => file,
    readOptionalSecretValue: () => null,
    setBanner() {},
    readJsonResponse: async () => null,
    BACKUP_TRANSFER_TIMEOUT_MS: 1800000,
    fetch: (url, options) => {requests.push({url, options}); return new Promise((_resolve, fail) => {reject = fail;});},
  });
  const names = ["importBackup", "syncBackupControls", "describeBackupRestoreFailure", "fetchOrReportStopped", "sessionRemainingMs", "fetchWithTimeout", "requestTimeoutError", "clearFieldError"];
  if (source.includes("function runImportBackup(")) names.push("runImportBackup", "runBackupOperation");
  const api = load(names, bindings);
  const first = api.importBackup(), second = api.importBackup();
  await Promise.resolve();
  assert.equal(first, second);
  assert.equal(arrayBufferCalls, 0);
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, "/api/admin/backup/inspect");
  assert.equal(requests[0].options.body, file);
  api.syncBackupControls(); assert.equal(bindings.elements.backupImportButton.disabled, true);
  reject(new Error("synthetic inspect failure")); await first;
  api.syncBackupControls(); assert.equal(bindings.elements.backupImportButton.disabled, false);
});
test("busy backup and debug exports coalesce and stay disabled through control sync", async () => {
  for (const operation of ["exportBackup", "exportDebugBundle"]) {
    let reject, posts = 0;
    const bindings = controls();
    Object.assign(bindings, {fetch: () => {posts++; return new Promise((_resolve, fail) => {reject = fail;});}, readOptionalSecretValue: () => null, setBanner() {}, refreshState: async () => {}, readJsonResponse: async () => null, BACKUP_TRANSFER_TIMEOUT_MS: 1800000});
    const api = load([operation, "syncBackupControls", "fetchOrReportStopped", "sessionRemainingMs", "fetchWithTimeout", "requestTimeoutError", "readDownloadOrError", ...(source.includes(`function run${operation[0].toUpperCase() + operation.slice(1)}(`) ? [`run${operation[0].toUpperCase() + operation.slice(1)}`, "runBackupOperation"] : [])], bindings);
    const first = api[operation](); const second = api[operation]();
    await Promise.resolve();
    api.syncBackupControls();
    assert.equal(posts, 1); assert.equal(first, second);
    const button = bindings.elements[operation === "exportBackup" ? "backupExportButton" : "debugExportButton"];
    assert.equal(button.disabled, true);
    reject(new Error("synthetic failure")); await first; api.syncBackupControls(); assert.equal(button.disabled, false);
  }
});

// #411 caller-level contract: a 2xx body that is a nonempty object but not the
// route's result must never show success, apply result state, or claim a
// definite failure; a confirmed refusal still says "failed".
function mutationProbe(name, fetchResult, extra = {}) {
  const banners = [];
  const elements = {setupResult: {}, setupCreateButton: {}, setupCreateDemoButton: {}, profileBuilderResult: {}, profileBuilderSaveButton: {}, setupProfile: {value: "keep-profile"}};
  const state = {systems: [{id: "existing"}], profiles: [{id: "source"}], loadedSystemId: "existing", selectedExistingSystemId: "existing", defaultSystemId: "existing", loadedBuilderProfileId: "source", selectedProfileId: "source"};
  let refreshes = 0, fetches = 0;
  const bindings = {
    state, elements,
    fetchJson: async () => {fetches++; if (fetchResult instanceof Error) throw fetchResult; return fetchResult;},
    refreshState: async () => {refreshes++;},
    setBanner(text, kind) {banners.push({text, kind});},
    secretFields: () => [],
    collectSetupPayload: () => ({label: "Synthetic", truenas_host: "https://nas.example.test", default_profile_id: elements.setupProfile.value}),
    updateCreateButton() {}, syncApiSecretReentry: () => "", redactSecretFields() {}, fetchStorageViewCandidates: async () => {}, getSystemById: () => null, renderAll() {},
    currentBuilderSourceProfile: () => ({id: "source"}),
    inheritedFirstBay: () => 0,
    readProfileBuilderDraft: () => ({id: "custom-draft", label: "Custom Draft", source_profile_id: "source", rows: 1, columns: 2, slot_count: 2}),
    resolveBuilderDraftLayout: () => ({slotLayoutForSave: [[0, 1]]}),
    getProfileById: () => null, loadProfileIntoBuilder() {}, renderProfileBuilder() {},
    renderProfileOptions() {}, renderProfilePreview() {}, renderProfileCatalog() {}, renderStorageViews() {},
    ...extra,
  };
  const api = load([name, "layoutProblem", "setupProblem", "setupValues", "builderValues", "setupDraftSnapshot", "recordSetupDraftChange", ...MUTATION_RESULT_HELPERS], bindings);
  return {api, state, elements, banners, counts: () => ({refreshes, fetches})};
}
function outcomeError(message, outcome, status) {
  const error = new Error(message); error.adminOutcome = outcome; error.outcomeUnknown = outcome === "unknown"; error.status = status; return error;
}
const MUTATIONS = [
  ["createSystem", "setupResult", {ok: true, system: {id: "new-system", label: "New"}, systems: []}],
  ["createDemoSystem", "setupResult", {ok: true, system: {id: "demo-builder-lab", label: "Demo"}, systems: [], profile: {id: "demo-builder-lab-chassis"}, profiles: []}],
  ["saveCustomProfile", "profileBuilderResult", {ok: true, profile: {id: "custom-draft", label: "Custom Draft"}, profiles: []}],
];
function draftState(state) {
  const { adminEditorOperationSeq, adminEditorOutcomes, ...draft } = state;
  return JSON.stringify(draft);
}
for (const [name, resultKey, valid] of MUTATIONS) {
  for (const [label, body] of [
    ["unexpected object", {unexpected: true}],
    ["ok without result", {ok: true}],
    ["non-boolean ok", {...valid, ok: "yes"}],
    ["result with blank id", JSON.parse(JSON.stringify(valid).replace(/"id":"[^"]+"/g, '"id":""'))],
  ]) {
    test(`${name} treats a 2xx ${label} as an unknown outcome, not success`, async () => {
      const probe = mutationProbe(name, body);
      const before = draftState(probe.state);
      await probe.api[name]();
      assert.equal(draftState(probe.state), before, "no draft state applied; operation bookkeeping is separate");
      assert.equal(probe.counts().refreshes, 0);
      assert.equal(probe.counts().fetches, 1, "no automatic retry");
      assert.ok(probe.banners.every((banner) => banner.kind !== "success"));
      const last = probe.banners.at(-1);
      assert.equal(last.kind, "warning");
      assert.match(last.text, /outcome is unknown/);
      assert.match(last.text, /may or may not have been applied/);
      assert.doesNotMatch(last.text, / failed:/);
      assert.equal(probe.elements[resultKey].textContent, last.text);
    });
  }
  test(`${name} reports an ambiguous fetch outcome as unknown and keeps the draft`, async () => {
    const probe = mutationProbe(name, outcomeError("Invalid JSON response (200). The change may or may not have been applied.", "unknown", 200));
    await probe.api[name]();
    assert.match(probe.banners.at(-1).text, /outcome is unknown.*Draft retained/);
    assert.doesNotMatch(probe.banners.at(-1).text, / failed:/);
    assert.equal(probe.counts().fetches, 1);
  });
  test(`${name} reports a confirmed refusal as a definite failure`, async () => {
    const probe = mutationProbe(name, outcomeError("Label already used.", "error", 409));
    await probe.api[name]();
    assert.match(probe.banners.at(-1).text, / failed: Label already used\./);
    assert.doesNotMatch(probe.banners.at(-1).text, /unknown/);
  });
  test(`${name} accepts the route's valid result`, async () => {
    const probe = mutationProbe(name, valid);
    await probe.api[name]();
    assert.equal(probe.banners.at(-1).kind, "success");
    assert.equal(probe.counts().refreshes, 1);
    if (name === "saveCustomProfile") {
      assert.equal(probe.state.setupDirty, true);
      assert.equal(probe.state.setupDraftRevision, 1);
    }
  });
}
test("fetchJson turns a malformed 2xx mutation body into an unknown outcome and a GET into an error", async () => {
  for (const [method, outcome] of [["POST", "unknown"], ["GET", "error"]]) {
    const {fetchJson} = load([...FETCH_JSON_HELPERS], {fetch: async () => ({ok: true, status: 200, headers: {get: () => ""}, json: async () => {throw new SyntaxError("<html>proxy</html>");}})});
    await assert.rejects(fetchJson("/synthetic", {method}), (error) => error.adminOutcome === outcome && error.protocolError === true && !/proxy/.test(error.message));
  }
});

test("explicit discard drops the timing draft; failure does not", async () => {
  const field = {value: "99", dataset: {runtimeBehaviorKey: "interval"}};
  const holder = {querySelectorAll: () => [field], set innerHTML(value) {field.value = value.match(/value="([^"]*)"/)[1];}};
  const state = {runtimeBehavior: {fields: [{key: "interval", value: 15, writable: true}]}};
  const elements = {runtimeBehaviorFields: holder, runtimeBehaviorDetail: {}, runtimeBehaviorSaveButton: {}, runtimeBehaviorResult: {}};
  const api = load(["saveRuntimeBehaviorSettings", "collectRuntimeBehaviorValues", "hasUnsavedRuntimeBehaviorChanges", "renderRuntimeBehaviorSettings", "discardRuntimeBehaviorDraft"], {state, elements, fetchJson: async () => {throw new Error("temporary network failure");}, setBanner() {}, escapeHtml: String, runtimeBehaviorOwnerLabel: () => "", renderRuntimeCards() {}});
  await api.saveRuntimeBehaviorSettings();
  assert.equal(field.value, "99");
  assert.doesNotMatch(elements.runtimeBehaviorResult.textContent, /discarded/);
  api.discardRuntimeBehaviorDraft();
  assert.equal(field.value, "15");
  assert.match(elements.runtimeBehaviorResult.textContent, /discarded/);
});

test("empty timing settings show an empty-state message and disable Save and Discard (#1882)", () => {
  const holder = { innerHTML: "", querySelectorAll: () => [] };
  const state = { runtimeBehavior: { fields: [] }, sessionStopped: false };
  const elements = {
    runtimeBehaviorFields: holder,
    runtimeBehaviorDetail: { textContent: "" },
    runtimeBehaviorSaveButton: { disabled: false },
    runtimeBehaviorDiscardButton: { disabled: false },
  };
  const api = load(["hasUnsavedRuntimeBehaviorChanges", "renderRuntimeBehaviorSettings"], {
    state, elements, escapeHtml: String, runtimeBehaviorOwnerLabel: () => "",
  });

  api.renderRuntimeBehaviorSettings();
  assert.match(holder.innerHTML, /No editable timing/);
  assert.equal(elements.runtimeBehaviorSaveButton.disabled, true);
  assert.equal(elements.runtimeBehaviorDiscardButton.disabled, true);

  state.runtimeBehavior = { fields: [{ key: "interval", value: 30, writable: true }] };
  api.renderRuntimeBehaviorSettings();
  assert.equal(elements.runtimeBehaviorSaveButton.disabled, false);
  assert.equal(elements.runtimeBehaviorDiscardButton.disabled, false);
});
