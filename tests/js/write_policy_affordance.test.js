"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = require("./helpers/main_page_source").mainPageSource();
const SHARED_HELPERS = require("../../app/static/ui_shared_helpers");
const TEMPLATE = fs.readFileSync(path.join(ROOT, "app/templates/index.html"), "utf8");
const FABRIC_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/sas_fabric_view.js"), "utf8");
const FABRIC_TEMPLATE = fs.readFileSync(path.join(ROOT, "app/templates/sas_fabric.html"), "utf8");
const ROUTES_SOURCE = fs.readFileSync(path.join(ROOT, "app/routes.py"), "utf8");

const NETWORK_REASON =
  "Writes are disabled: this deployment runs the read UI in network auth mode. "
  + "Set ADMIN_AUTH_MODE=basic to enable mapping, LED and alias changes.";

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
  const sandbox = vm.createContext({
    URLSearchParams,
    describeSharedWriteRejection: SHARED_HELPERS.describeWriteRejection,
    buildAuthenticatedHeaders: SHARED_HELPERS.buildAuthenticatedHeaders,
    applyWriteRejection: SHARED_HELPERS.applyWriteRejection,
    resolveSnapshotWritePolicy: SHARED_HELPERS.resolveSnapshotWritePolicy,
    ...context,
  });
  const source = names.map((name) => functionSource(APP_SOURCE, name)).join("\n");
  const exports = names.map((name) => `this.__${name} = ${name};`).join("\n");
  vm.runInContext(`${source}\n${exports}`, sandbox, { filename: "write-policy-affordance.behavior.js" });
  return Object.fromEntries(names.map((name) => [name, sandbox[`__${name}`]]));
}

function loadFabricFunctions(names, context = {}) {
  const sandbox = vm.createContext({ uiShared: SHARED_HELPERS, ...context });
  const source = names.map((name) => functionSource(FABRIC_SOURCE, name)).join("\n");
  const exports = names.map((name) => `this.__${name} = ${name};`).join("\n");
  vm.runInContext(`${source}\n${exports}`, sandbox, { filename: "fabric-write-policy.behavior.js" });
  return Object.fromEntries(names.map((name) => [name, sandbox[`__${name}`]]));
}

function classList(initial = []) {
  const values = new Set(initial);
  return {
    add(name) { values.add(name); },
    remove(name) { values.delete(name); },
    toggle(name, force) {
      if (force === undefined ? !values.has(name) : force) values.add(name);
      else values.delete(name);
    },
    contains(name) { return values.has(name); },
  };
}

function control(name) {
  return {
    name,
    disabled: false,
    title: "",
    dataset: {},
    attributes: {},
    setAttribute(key, value) { this.attributes[key] = value; },
    getAttribute(key) { return this.attributes[key] ?? null; },
    hasAttribute(key) { return Object.hasOwn(this.attributes, key); },
    removeAttribute(key) { delete this.attributes[key]; },
  };
}

const SUBMIT_SELECTOR = 'button[type="submit"]';

const POLICY_FUNCTIONS = [
  "normalizeWritePolicy",
  "writePolicyAllowsWrites",
  "writePolicyReason",
  "writePolicyControls",
  "syncWritePolicyControls",
  "renderWritePolicyNotice",
  "renderReadUiAuth",
  "applyWritePolicy",
  "clearReadUiAuthorization",
  "handleWriteRejection",
  "describeWriteRejection",
  "syncWritePolicyFromSnapshot",
  "writeBlockedByPolicy",
];

const AUTH_FUNCTIONS = [
  "encodeBasicAuthorization",
  "readUiAuthenticatedHeaders",
  "fetchJson",
  "clearReadUiAuthorization",
];

function buildHarness(writePolicy) {
  const statuses = [];
  const ledButtons = [control("led-identify"), control("led-clear")];
  const diskInventorySyncButtons = [control("disk-sync-multipath"), control("disk-sync-full")];
  const clearMappingButton = control("clear-mapping");
  const importMappingsButton = control("import-mappings");
  const enclosureAliasEditButton = control("alias-edit");
  const enclosureAliasClear = control("alias-clear");
  const mappingSubmit = control("mapping-save");
  const aliasSubmit = control("alias-save");
  const mappingForm = { querySelector: (selector) => (selector === SUBMIT_SELECTOR ? mappingSubmit : null) };
  const enclosureAliasForm = { querySelector: (selector) => (selector === SUBMIT_SELECTOR ? aliasSubmit : null) };
  const writePolicyNotice = { textContent: "", classList: classList(["hidden"]) };
  const state = { snapshotMode: false, writePolicy };
  const body = { classList: classList([]) };
  const fns = loadFunctions(POLICY_FUNCTIONS, {
    state,
    document: { body },
    ledButtons,
    diskInventorySyncButtons,
    clearMappingButton,
    importMappingsButton,
    enclosureAliasEditButton,
    enclosureAliasClear,
    mappingForm,
    enclosureAliasForm,
    writePolicyNotice,
    readUiAuthPanel: null,
    readUiAuthUsername: null,
    readUiAuthPassword: null,
    setStatus(message, tone) { statuses.push({ message, tone }); },
  });
  const controls = [
    ...ledButtons,
    ...diskInventorySyncButtons,
    clearMappingButton,
    importMappingsButton,
    enclosureAliasEditButton,
    enclosureAliasClear,
    mappingSubmit,
    aliasSubmit,
  ];
  return { fns, state, controls, writePolicyNotice, statuses, body };
}

test("a missing bootstrap policy means writes stay enabled (snapshot artifacts unaffected)", () => {
  const { fns } = buildHarness(undefined);
  // Spread copies the sandbox-realm object so deepEqual compares values, not prototypes.
  const normalize = (raw) => ({ ...fns.normalizeWritePolicy(raw) });
  assert.deepEqual(normalize(undefined), { enabled: true, mode: "", reason: "", publicOrigin: "" });
  assert.deepEqual(normalize(null), { enabled: true, mode: "", reason: "", publicOrigin: "" });
  assert.deepEqual(normalize({ enabled: true, mode: "basic", reason: "" }), {
    enabled: true,
    mode: "basic",
    reason: "",
    publicOrigin: "",
  });
  assert.deepEqual(normalize({ enabled: false, mode: "network", reason: NETWORK_REASON, public_origin: "https://nas.example.test" }), {
    enabled: false,
    mode: "network",
    reason: NETWORK_REASON,
    publicOrigin: "https://nas.example.test",
  });
});

test("a disabled Basic-mode policy disables every write control with the reason and a notice", () => {
  const { fns, state, controls, writePolicyNotice } = buildHarness(undefined);
  state.writePolicy = fns.normalizeWritePolicy({ enabled: false, mode: "basic", reason: NETWORK_REASON });

  fns.renderWritePolicyNotice();
  fns.syncWritePolicyControls();

  assert.equal(fns.writePolicyAllowsWrites(), false);
  for (const element of controls) {
    assert.equal(element.disabled, true, `${element.name} must be disabled`);
    assert.equal(element.title, NETWORK_REASON, `${element.name} must carry the reason`);
    assert.equal(element.attributes["aria-describedby"], "write-policy-notice", `${element.name} must reference the notice`);
  }
  assert.equal(writePolicyNotice.textContent, NETWORK_REASON);
  assert.equal(writePolicyNotice.classList.contains("hidden"), false);
});

test("an enabled policy leaves the controls and notice untouched", () => {
  const { fns, state, controls, writePolicyNotice } = buildHarness(undefined);
  state.writePolicy = fns.normalizeWritePolicy({ enabled: true, mode: "basic", reason: "" });

  fns.renderWritePolicyNotice();
  fns.syncWritePolicyControls();

  for (const element of controls) {
    assert.equal(element.disabled, false, `${element.name} must stay enabled`);
    assert.equal(element.title, "");
    assert.equal(element.attributes["aria-describedby"], undefined);
  }
  assert.equal(writePolicyNotice.textContent, "");
  assert.equal(writePolicyNotice.classList.contains("hidden"), true);
  assert.equal(fns.writeBlockedByPolicy(), false);
});

test("sign-in restores policy-owned controls without changing independently disabled controls", () => {
  const { fns, state, controls } = buildHarness({ enabled: false, mode: "basic", reason: NETWORK_REASON });
  const policyOwned = controls[0];
  const independentlyDisabled = controls[1];
  policyOwned.title = "Identify this bay";
  policyOwned.setAttribute("aria-describedby", "slot-help");
  independentlyDisabled.disabled = true;
  independentlyDisabled.title = "LED unavailable";
  independentlyDisabled.setAttribute("aria-describedby", "led-help");

  fns.syncWritePolicyControls();
  assert.equal(policyOwned.disabled, true);
  assert.equal(policyOwned.title, NETWORK_REASON);
  assert.equal(independentlyDisabled.disabled, true);
  assert.equal(independentlyDisabled.title, "LED unavailable");
  assert.equal(independentlyDisabled.getAttribute("aria-describedby"), "led-help");

  state.writePolicy = { enabled: true, mode: "basic", reason: "" };
  fns.syncWritePolicyControls();
  assert.equal(policyOwned.disabled, false);
  assert.equal(policyOwned.title, "Identify this bay");
  assert.equal(policyOwned.getAttribute("aria-describedby"), "slot-help");
  assert.equal(independentlyDisabled.disabled, true);
  assert.equal(independentlyDisabled.title, "LED unavailable");
  assert.equal(independentlyDisabled.getAttribute("aria-describedby"), "led-help");
});

test("a 401 write response applies the server detail as the disabled reason", () => {
  const { fns, state, controls, writePolicyNotice, statuses } = buildHarness({ enabled: true, mode: "basic", reason: "" });

  const denied = new Error("Main UI authentication required.");
  denied.status = 401;
  denied.detail = "Main UI authentication required.";
  assert.equal(fns.handleWriteRejection(denied), true);

  assert.equal(state.writePolicy.enabled, false);
  assert.equal(state.writePolicy.mode, "basic");
  assert.equal(state.writePolicy.reason, "Main UI authentication required.");
  for (const element of controls) {
    assert.equal(element.disabled, true, `${element.name} must be disabled after a rejected write`);
    assert.equal(element.title, "Main UI authentication required.");
  }
  assert.equal(writePolicyNotice.textContent, "Main UI authentication required.");
  assert.equal(writePolicyNotice.classList.contains("hidden"), false);

  assert.equal(fns.writeBlockedByPolicy(), true);
  assert.deepEqual(statuses, [{ message: "Main UI authentication required.", tone: "error" }]);
});

test("describeWriteRejection still recognises the pre-rename Read UI wording", () => {
  const { fns, state } = buildHarness({
    enabled: true,
    mode: "network",
    reason: "",
    publicOrigin: "https://nas.example.test",
  });
  for (const detail of [
    "Cross-origin Read UI mutation rejected.",
    "Cross-origin Main UI mutation rejected.",
  ]) {
    assert.equal(
      fns.describeWriteRejection({ status: 403, detail }),
      "This server does not allow changes from this address. Open the UI at https://nas.example.test.",
      detail,
    );
  }
  state.writePolicy.publicOrigin = "";
  for (const detail of [
    "Read UI authorization mode is unavailable.",
    "Main UI authorization mode is unavailable.",
  ]) {
    assert.equal(
      fns.describeWriteRejection({ status: 403, detail }),
      "This server does not allow changes from this address.",
      detail,
    );
  }
});

test("a 403 refuses one request in plain words and leaves every write control usable", () => {
  const { fns, state, controls, writePolicyNotice } = buildHarness({
    enabled: true,
    mode: "network",
    reason: "",
    publicOrigin: "https://nas.example.test",
  });

  const rejected = new Error("Cross-origin Main UI mutation rejected.");
  rejected.status = 403;
  rejected.detail = "Cross-origin Main UI mutation rejected.";
  assert.equal(fns.handleWriteRejection(rejected), true);

  assert.equal(rejected.message, "This server does not allow changes from this address. Open the UI at https://nas.example.test.");
  assert.equal(state.writePolicy.enabled, true);
  for (const element of controls) {
    assert.equal(element.disabled, false, `${element.name} must stay usable after a per-request refusal`);
  }
  assert.equal(writePolicyNotice.classList.contains("hidden"), true);
  assert.equal(fns.writeBlockedByPolicy(), false);

  state.writePolicy.publicOrigin = "";
  const unavailable = new Error("Main UI authorization mode is unavailable.");
  unavailable.status = 403;
  unavailable.detail = "Main UI authorization mode is unavailable.";
  fns.handleWriteRejection(unavailable);
  assert.equal(unavailable.message, "This server does not allow changes from this address.");

  const other = new Error("Slot 4 is outside configured layout.");
  other.status = 403;
  other.detail = "Slot 4 is outside configured layout.";
  fns.handleWriteRejection(other);
  assert.equal(other.message, "Slot 4 is outside configured layout.");
});

test("every inventory refresh re-syncs the write policy from the server", () => {
  const { fns, state, controls } = buildHarness({ enabled: false, mode: "network", reason: "Stale refusal." });
  fns.syncWritePolicyControls();
  assert.equal(controls[0].disabled, true);

  assert.equal(fns.syncWritePolicyFromSnapshot({ slots: [] }), false, "a snapshot without a policy changes nothing");
  assert.equal(state.writePolicy.enabled, false);

  assert.equal(
    fns.syncWritePolicyFromSnapshot({ write_policy: { enabled: true, mode: "network", reason: "", public_origin: "https://nas.example.test" } }),
    true,
  );
  assert.equal(state.writePolicy.enabled, true);
  assert.equal(state.writePolicy.publicOrigin, "https://nas.example.test");
  for (const element of controls) {
    assert.equal(element.disabled, false, `${element.name} follows the server policy after a refresh`);
  }

  state.writeAuthorization = "Basic synthetic";
  fns.syncWritePolicyFromSnapshot({ write_policy: { enabled: false, mode: "basic", reason: "Sign in first." } });
  assert.equal(state.writePolicy.enabled, true, "a signed-in Basic-mode page keeps its sign-in");
  assert.equal(state.writePolicy.mode, "basic");

  state.writeAuthorization = null;
  fns.syncWritePolicyFromSnapshot({ write_policy: { enabled: false, mode: "basic", reason: "Sign in first." } });
  assert.equal(state.writePolicy.enabled, false);
  assert.equal(state.writePolicy.reason, "Sign in first.");
});

test("an open page follows UI_READ_ONLY with the next refresh (#1786)", () => {
  const { fns, body } = buildHarness({ enabled: true, mode: "network", reason: "" });
  for (const mode of ["read_only", "network"]) {
    fns.syncWritePolicyFromSnapshot({ write_policy: { enabled: mode === "network", mode, reason: "" } });
    assert.equal(body.classList.contains("read-only-display"), mode === "read_only");
  }
});

test("other write failures do not change the policy", () => {
  const { fns, state, controls } = buildHarness({ enabled: true, mode: "basic", reason: "" });

  const conflict = new Error("Mapping revision changed.");
  conflict.status = 409;
  conflict.detail = "Mapping revision changed.";
  assert.equal(fns.handleWriteRejection(conflict), false);
  assert.equal(fns.handleWriteRejection(new Error("network down")), false);
  assert.equal(fns.handleWriteRejection(null), false);

  assert.equal(state.writePolicy.enabled, true);
  for (const element of controls) {
    assert.equal(element.disabled, false);
  }
});

test("fetchJson exposes the HTTP status and server detail on the thrown error", async () => {
  const { fetchJson } = loadFunctions(["fetchJson"], {
    fetch: async () => ({
      ok: false,
      status: 403,
      json: async () => ({ ok: false, detail: "Read UI mutations require ADMIN_AUTH_MODE=basic." }),
    }),
  });

  await assert.rejects(fetchJson("/api/slots/0/led", { method: "POST" }), (error) => {
    assert.equal(error.status, 403);
    assert.equal(error.detail, "Read UI mutations require ADMIN_AUTH_MODE=basic.");
    assert.equal(error.message, "Read UI mutations require ADMIN_AUTH_MODE=basic.");
    return true;
  });

  const { fetchJson: fetchJsonNoBody } = loadFunctions(["fetchJson"], {
    fetch: async () => ({
      ok: false,
      status: 401,
      json: async () => { throw new SyntaxError("no body"); },
    }),
  });
  await assert.rejects(fetchJsonNoBody("/api/slots/0/mapping", { method: "POST" }), (error) => {
    assert.equal(error.status, 401);
    assert.equal(error.message, "Request failed with 401");
    return true;
  });
});

test("every guarded write handler checks the policy first and reports rejections", () => {
  for (const name of ["sendLedAction", "saveMapping", "clearMapping", "importMappingsFromFile", "submitEnclosureAlias"]) {
    const source = functionSource(APP_SOURCE, name);
    assert.match(source, /if \(writeBlockedByPolicy\(\)\) \{/, `${name} must refuse a write the policy forbids`);
    assert.match(source, /handleWriteRejection\(error\)/, `${name} must apply a 401/403 rejection`);
  }
  const diskSyncSource = functionSource(APP_SOURCE, "runDiskInventorySync");
  assert.match(diskSyncSource, /writeBlockedByPolicy\(\)/, "runDiskInventorySync must refuse a write the policy forbids");
  assert.match(diskSyncSource, /handleWriteRejection\(error\)/, "runDiskInventorySync must apply a 401/403 rejection");
  assert.match(functionSource(APP_SOURCE, "setMappingFormEnabled"), /syncWritePolicyControls\(\)/);
  assert.match(APP_SOURCE, /writePolicy: normalizeWritePolicy\(bootstrap\.writePolicy\)/);
  assert.match(TEMPLATE, /id="write-policy-notice"/);
  assert.match(TEMPLATE, /writePolicy: \{\{ write_policy_json \| default\("null"\) \| script_json_text \}\}/);
});

test("Storage Fabric bootstrap and alias markup carry the same write policy", () => {
  assert.match(ROUTES_SOURCE, /"writePolicy": resolve_read_ui_write_policy\(request\)/);
  assert.match(FABRIC_SOURCE, /writePolicy: normalizeFabricWritePolicy\(bootstrap\.writePolicy\)/);
  assert.match(FABRIC_TEMPLATE, /id="fabric-write-policy-notice"/);

  const renderAliasRow = functionSource(FABRIC_SOURCE, "renderAliasRow");
  assert.match(renderAliasRow, /fabricAliasWriteAttributes\(\)/);
  const saveAliasFromForm = functionSource(FABRIC_SOURCE, "saveAliasFromForm");
  assert.match(saveAliasFromForm, /if \(fabricWriteBlockedByPolicy\(\)\) \{/);
  assert.match(saveAliasFromForm, /handleFabricWriteRejection\(error\)/);
  const handleFabricActivation = functionSource(FABRIC_SOURCE, "handleFabricActivation");
  assert.match(handleFabricActivation, /if \(fabricWriteBlockedByPolicy\(\)\) \{/);
});

test("Storage Fabric rejects blocked alias writes and adopts 401/403 details", () => {
  const state = {
    snapshot: { selected_system_id: "synthetic-system", selected_enclosure_id: "enc-a" },
    fabric: { system_id: "synthetic-system", selected_enclosure_id: "enc-a" },
    selectedSystemId: "synthetic-system",
    selectedEnclosureId: "enc-a",
    fabricScopeReady: true,
    loading: false,
    refreshRequestToken: 0,
    aliasEditGeneration: 0,
    writePolicy: { enabled: false, mode: "network", reason: NETWORK_REASON },
    error: null,
  };
  const fns = loadFabricFunctions([
    "normalizeFabricWritePolicy",
    "fabricWritePolicyAllowsWrites",
    "fabricWritePolicyReason",
    "matchesFabricScope",
    "fabricScopeIsCurrent",
    "fabricAliasWriteAttributes",
    "fabricWriteBlockedByPolicy",
    "clearFabricAuthorization",
    "handleFabricWriteRejection",
  ], { state, elements: { authPassword: null } });

  assert.equal(fns.fabricWritePolicyAllowsWrites(), false);
  assert.equal(
    fns.fabricAliasWriteAttributes(),
    ' disabled aria-describedby="fabric-write-policy-notice"',
  );
  assert.equal(fns.fabricWriteBlockedByPolicy(), true);
  assert.equal(state.error, NETWORK_REASON);

  state.writePolicy = fns.normalizeFabricWritePolicy({ enabled: true, mode: "basic", reason: "" });
  const denied = new Error("Main UI authentication required.");
  denied.status = 401;
  denied.detail = "Main UI authentication required.";
  assert.equal(fns.handleFabricWriteRejection(denied), true);
  assert.equal(state.writePolicy.enabled, false);
  assert.equal(state.writePolicy.mode, "basic");
  assert.equal(state.writePolicy.reason, "Main UI authentication required.");
  assert.equal(state.error, "Main UI authentication required.");

  state.writePolicy = fns.normalizeFabricWritePolicy({ enabled: true, mode: "network", reason: "" });
  assert.equal(fns.fabricScopeIsCurrent(), true);
  assert.equal(fns.fabricAliasWriteAttributes(), "");
  state.loading = true;
  assert.equal(fns.fabricScopeIsCurrent(), false);
  assert.match(fns.fabricAliasWriteAttributes(), /disabled/);
  state.loading = false;
  state.selectedEnclosureId = "enc-b";
  assert.equal(fns.fabricScopeIsCurrent(), false);
  assert.match(fns.fabricAliasWriteAttributes(), /disabled/);
  assert.equal(state.writePolicy.enabled, true, "scope admission does not rewrite auth policy");
  state.selectedEnclosureId = "enc-a";
  state.snapshot.selected_enclosure_id = "enc-b";
  assert.equal(fns.fabricScopeIsCurrent(), false);
  assert.match(fns.fabricAliasWriteAttributes(), /disabled/);
  state.snapshot.selected_enclosure_id = "enc-a";
  const forbidden = new Error("Synthetic origin refusal.");
  forbidden.status = 403;
  forbidden.detail = "Synthetic origin refusal.";
  assert.equal(fns.handleFabricWriteRejection(forbidden), true);
  assert.equal(state.writePolicy.enabled, true, "a 403 refuses one rename and leaves controls usable (#1950)");
  assert.equal(fns.fabricAliasWriteAttributes(), "");
  assert.equal(state.error, "Synthetic origin refusal.");

  state.writePolicy = fns.normalizeFabricWritePolicy({
    enabled: true, mode: "network", reason: "", public_origin: "https://jbod.example.test",
  });
  const originDenied = new Error("Cross-origin Main UI mutation rejected.");
  originDenied.status = 403;
  originDenied.detail = "Cross-origin Main UI mutation rejected.";
  assert.equal(fns.handleFabricWriteRejection(originDenied), true);
  assert.equal(state.writePolicy.enabled, true);
  assert.equal(state.error, "This server does not allow changes from this address. Open the UI at https://jbod.example.test.");
});

test("main UI Basic credentials stay in memory and are sent only on explicit same-origin auth requests", async () => {
  const requests = [];
  const state = {
    writeAuthorization: null,
    writePolicy: { enabled: false, mode: "basic", reason: "Sign in." },
  };
  const window = {
    location: {
      href: "https://ui.example.test/enclosures",
      origin: "https://ui.example.test",
    },
  };
  const fetch = async (url, options) => {
    requests.push({ url, options });
    return { ok: true, status: 200, json: async () => ({ ok: true }) };
  };
  const fns = loadFunctions(AUTH_FUNCTIONS, {
    state,
    window,
    fetch,
    TextEncoder,
    URL,
    btoa: (value) => Buffer.from(value, "binary").toString("base64"),
    readUiAuthUsername: null,
    readUiAuthPassword: null,
  });

  state.writeAuthorization = fns.encodeBasicAuthorization("opérator", "pässphrase");
  assert.match(state.writeAuthorization, /^Basic [A-Za-z0-9+/]+=*$/);

  await fns.fetchJson("/api/inventory");
  await fns.fetchJson("/api/read-ui/auth/verify", { readUiAuth: true });

  assert.equal(requests[0].options.headers.Authorization, undefined);
  assert.equal(requests[1].options.headers.Authorization, state.writeAuthorization);
  await assert.rejects(
    fns.fetchJson("https://attacker.example/write", { readUiAuth: true }),
    /same-origin/,
  );
  assert.equal(requests.length, 2, "cross-origin rejection must happen before fetch");

  fns.clearReadUiAuthorization();
  assert.equal(state.writeAuthorization, null);
  await assert.rejects(
    fns.fetchJson("/api/slots/0/led", { method: "POST", readUiAuth: true }),
    /Sign in/,
  );
  assert.equal(requests.length, 2, "signed-out rejection must happen before fetch");
});

test("network-mode main and Storage Fabric mutations do not require Basic credentials", async () => {
  for (const load of [loadFunctions, loadFabricFunctions]) {
    const requests = [];
    const state = {
      writeAuthorization: null,
      writePolicy: { enabled: true, mode: "network", reason: "" },
    };
    const window = {
      location: {
        href: "https://ui.example.test/enclosures",
        origin: "https://ui.example.test",
      },
    };
    const fetch = async (url, options) => {
      requests.push({ url, options });
      return { ok: true, status: 200, json: async () => ({ ok: true }) };
    };
    const fns = load(["readUiAuthenticatedHeaders", "fetchJson"], {
      state,
      window,
      fetch,
      URL,
    });

    await fns.fetchJson("/api/slots/0/led", { method: "POST", readUiAuth: true });

    assert.equal(requests.length, 1);
    assert.equal(requests[0].options.headers.Authorization, undefined);
  }
});

test("successful sign-in rerenders feature-owned control state before exposing writes", async () => {
  const state = {
    snapshotMode: false,
    writePolicy: { enabled: false, mode: "basic", reason: "Sign in." },
    writeAuthorization: null,
    writeAuthPending: false,
  };
  let renderCount = 0;
  const fns = loadFunctions(["submitReadUiSignIn"], {
    state,
    readUiAuthUsername: { value: "operator" },
    readUiAuthPassword: { value: "synthetic-passphrase" },
    encodeBasicAuthorization: () => "Basic synthetic",
    renderReadUiAuth() {},
    fetchJson: async () => ({ ok: true }),
    applyWritePolicy(policy) { state.writePolicy = policy; },
    renderAll() { renderCount += 1; },
    setStatus() {},
    clearReadUiAuthorization() { state.writeAuthorization = null; },
  });

  await fns.submitReadUiSignIn({ preventDefault() {} });

  assert.equal(state.writePolicy.enabled, true);
  assert.equal(renderCount, 1);
});

test("sign-out clears the in-memory header and both credential fields on both live pages", () => {
  const mainState = { writeAuthorization: "Basic synthetic" };
  const mainUsername = { value: "operator" };
  const mainPassword = { value: "passphrase" };
  const main = loadFunctions(["clearReadUiAuthorization"], {
    state: mainState,
    readUiAuthUsername: mainUsername,
    readUiAuthPassword: mainPassword,
  });
  main.clearReadUiAuthorization();
  assert.equal(mainState.writeAuthorization, null);
  assert.equal(mainUsername.value, "");
  assert.equal(mainPassword.value, "");

  const fabricState = { writeAuthorization: "Basic synthetic" };
  const fabricUsername = { value: "operator" };
  const fabricPassword = { value: "passphrase" };
  const fabric = loadFabricFunctions(["clearFabricAuthorization"], {
    state: fabricState,
    elements: { authUsername: fabricUsername, authPassword: fabricPassword },
  });
  fabric.clearFabricAuthorization();
  assert.equal(fabricState.writeAuthorization, null);
  assert.equal(fabricUsername.value, "");
  assert.equal(fabricPassword.value, "");
});

test("late credential verification cannot re-enable writes after sign-out on either live page", async () => {
  let resolveMainVerification;
  const mainVerification = new Promise((resolve) => { resolveMainVerification = resolve; });
  const mainState = {
    snapshotMode: false,
    writePolicy: { enabled: false, mode: "basic", reason: "Sign in." },
    writeAuthorization: null,
    writeAuthPending: false,
    writeAuthRequestToken: 0,
  };
  const main = loadFunctions([
    "clearReadUiAuthorization",
    "submitReadUiSignIn",
    "signOutReadUi",
  ], {
    state: mainState,
    readUiAuthUsername: { value: "operator" },
    readUiAuthPassword: { value: "synthetic-passphrase" },
    encodeBasicAuthorization: () => "Basic synthetic",
    renderReadUiAuth() {},
    fetchJson: async () => mainVerification,
    applyWritePolicy(policy) { mainState.writePolicy = policy; },
    renderAll() {},
    setStatus() {},
  });

  const mainPending = main.submitReadUiSignIn({ preventDefault() {} });
  main.signOutReadUi();
  resolveMainVerification({ ok: true });
  await mainPending;

  assert.equal(mainState.writeAuthorization, null);
  assert.equal(mainState.writePolicy.enabled, false);
  assert.equal(mainState.writeAuthPending, false);

  let resolveFabricVerification;
  const fabricVerification = new Promise((resolve) => { resolveFabricVerification = resolve; });
  const fabricState = {
    writePolicy: { enabled: false, mode: "basic", reason: "Sign in." },
    writeAuthorization: null,
    writeAuthPending: false,
    writeAuthRequestToken: 0,
    error: null,
  };
  const elements = {
    authUsername: { value: "operator" },
    authPassword: { value: "synthetic-passphrase" },
  };
  let verificationUrl;
  const fabric = loadFabricFunctions([
    "appUrl",
    "clearFabricAuthorization",
    "submitFabricReadUiSignIn",
    "signOutFabricReadUi",
  ], {
    URL,
    document: { baseURI: "https://nas.example.test/jbod/sas-fabric" },
    state: fabricState,
    elements,
    encodeFabricBasicAuthorization: () => "Basic synthetic",
    renderFabricReadUiAuth() {},
    fetchJson: async (url) => {
      verificationUrl = url;
      return fabricVerification;
    },
    render() {},
  });

  const fabricPending = fabric.submitFabricReadUiSignIn({ preventDefault() {} });
  assert.equal(verificationUrl, "/jbod/api/read-ui/auth/verify");
  fabric.signOutFabricReadUi();
  resolveFabricVerification({ ok: true });
  await fabricPending;

  assert.equal(fabricState.writeAuthorization, null);
  assert.equal(fabricState.writePolicy.enabled, false);
  assert.equal(fabricState.writeAuthPending, false);
});

test("a signed-in 403 state reports that writes remain blocked on both live pages", () => {
  const node = () => ({
    disabled: false,
    textContent: "",
    classList: { toggle() {} },
  });
  const mainStatus = node();
  const main = loadFunctions(["writePolicyAllowsWrites", "writePolicyReason", "renderReadUiAuth"], {
    state: {
      snapshotMode: false,
      writeAuthorization: "Basic synthetic",
      writeAuthPending: false,
      writePolicy: { enabled: false, mode: "basic", reason: "Origin is not allowed." },
    },
    readUiAuthPanel: node(),
    readUiAuthForm: node(),
    readUiAuthUsername: node(),
    readUiAuthPassword: node(),
    readUiAuthSubmit: node(),
    readUiAuthSignOut: node(),
    readUiAuthStatus: mainStatus,
  });
  main.renderReadUiAuth();
  assert.match(mainStatus.textContent, /changes are blocked/i);
  assert.match(mainStatus.textContent, /Origin is not allowed/);

  const fabricStatus = node();
  const fabric = loadFabricFunctions([
    "fabricWritePolicyAllowsWrites",
    "fabricWritePolicyReason",
    "renderFabricReadUiAuth",
  ], {
    state: {
      writeAuthorization: "Basic synthetic",
      writeAuthPending: false,
      writePolicy: { enabled: false, mode: "basic", reason: "Origin is not allowed." },
    },
    elements: {
      authPanel: node(),
      authForm: node(),
      authUsername: node(),
      authPassword: node(),
      authSubmit: node(),
      authSignOut: node(),
      authStatus: fabricStatus,
    },
  });
  fabric.renderFabricReadUiAuth();
  assert.match(fabricStatus.textContent, /writes are blocked/i);
  assert.match(fabricStatus.textContent, /Origin is not allowed/);
});

test("main and Storage Fabric templates expose memory-only sign-in and explicit sign-out controls", () => {
  for (const [template, prefix] of [[TEMPLATE, "read-ui"], [FABRIC_TEMPLATE, "fabric-read-ui"]]) {
    assert.match(template, new RegExp(`id="${prefix}-auth-form"`));
    assert.match(template, new RegExp(`id="${prefix}-auth-username"[^>]+autocomplete="(off|username)"`));
    assert.match(template, new RegExp(`id="${prefix}-auth-password"[^>]+type="password"[^>]+autocomplete="(off|current-password)"`));
    assert.match(template, new RegExp(`id="${prefix}-auth-sign-out"`));
  }
  // The main page lets a password manager fill the form; the memory-only
  // lifecycle below is what keeps credentials out of storage, not autocomplete.
  assert.match(TEMPLATE, /id="read-ui-auth-username"[^>]+autocomplete="username"/);
  assert.match(TEMPLATE, /id="read-ui-auth-password"[^>]+autocomplete="current-password"/);
  const credentialLifecycleSource = [
    functionSource(APP_SOURCE, "submitReadUiSignIn"),
    functionSource(APP_SOURCE, "clearReadUiAuthorization"),
    functionSource(APP_SOURCE, "signOutReadUi"),
    functionSource(FABRIC_SOURCE, "submitFabricReadUiSignIn"),
    functionSource(FABRIC_SOURCE, "clearFabricAuthorization"),
    functionSource(FABRIC_SOURCE, "signOutFabricReadUi"),
  ].join("\n");
  assert.doesNotMatch(credentialLifecycleSource, /localStorage|sessionStorage|document\.cookie/);
});

test("every main and Storage Fabric mutation explicitly opts into the in-memory authorization header", () => {
  for (const name of ["sendLedAction", "saveMapping", "clearMapping", "importMappingsFromFile", "submitEnclosureAlias"]) {
    assert.match(functionSource(APP_SOURCE, name), /readUiAuth:\s*true/, `${name} must request the memory-only header`);
  }
  assert.match(functionSource(FABRIC_SOURCE, "saveAliasFromForm"), /readUiAuth:\s*true/);
});

test("a policy refresh keeps the configured public origin for wrong-origin guidance", async () => {
  const state = {
    snapshotMode: false,
    writePolicy: {
      enabled: false,
      mode: "basic",
      reason: "Sign in to enable mapping, LED, and alias changes.",
      publicOrigin: "https://nas.example.test",
    },
    writeAuthorization: null,
    writeAuthPending: false,
    writeAuthRequestToken: 0,
  };
  const fns = loadFunctions([...POLICY_FUNCTIONS, "submitReadUiSignIn"], {
    state,
    document: {},
    ledButtons: [control("led-identify")],
    clearMappingButton: control("clear-mapping"),
    importMappingsButton: control("import-mappings"),
    enclosureAliasEditButton: control("alias-edit"),
    enclosureAliasClear: control("alias-clear"),
    mappingForm: null,
    enclosureAliasForm: null,
    writePolicyNotice: { textContent: "", classList: classList(["hidden"]) },
    readUiAuthPanel: null,
    readUiAuthUsername: { value: "operator", disabled: false },
    readUiAuthPassword: { value: "synthetic-passphrase", disabled: false },
    encodeBasicAuthorization: () => "Basic synthetic",
    fetchJson: async () => ({ ok: true }),
    renderAll() {},
    setStatus() {},
  });
  const crossOrigin = { status: 403, detail: "Cross-origin Main UI mutation rejected." };

  await fns.submitReadUiSignIn({ preventDefault() {} });

  assert.equal(state.writePolicy.enabled, true);
  assert.equal(state.writePolicy.publicOrigin, "https://nas.example.test");
  assert.equal(
    fns.describeWriteRejection(crossOrigin),
    "This server does not allow changes from this address. Open the UI at https://nas.example.test.",
  );

  // A later refresh whose payload omits the origin must not erase it either.
  fns.syncWritePolicyFromSnapshot({ write_policy: { enabled: true, mode: "basic", reason: "" } });
  assert.equal(state.writePolicy.publicOrigin, "https://nas.example.test");

  // A server that reports a different origin still wins.
  fns.syncWritePolicyFromSnapshot({
    write_policy: { enabled: true, mode: "basic", reason: "", public_origin: "https://jbod.example.test" },
  });
  assert.equal(state.writePolicy.publicOrigin, "https://jbod.example.test");
});

test("applyWritePolicy locks and unlocks disk-sync buttons in lockstep with write capability", () => {
  const makeSyncButton = (mode) => ({
    ...control(`disk-sync-${mode}`),
    dataset: { diskInventorySyncMode: mode },
    classList: classList([]),
    textContent: "",
  });
  const multipathButton = makeSyncButton("multipath");
  const fullButton = makeSyncButton("full");
  const diskInventorySyncButtons = [multipathButton, fullButton];
  const diskInventorySyncControls = { classList: classList(["hidden"]) };
  const state = {
    snapshotMode: false,
    selectedSystemId: "system-a",
    snapshot: {
      selected_system_id: "system-a",
      capabilities: { write_rules_installed: { status: "available" } },
      sources: { ssh: { enabled: true, ok: true } },
    },
    diskInventorySync: { inFlight: false },
    writePolicy: { enabled: true, mode: "basic", reason: "", publicOrigin: "" },
    writeAuthorization: "Basic synthetic",
    writeAuthPending: false,
    writeAuthRequestToken: 0,
  };
  const fns = loadFunctions([
    ...POLICY_FUNCTIONS,
    "signOutReadUi",
    "diskInventorySyncPlatformSupported",
    "diskInventorySyncModeSpec",
    "bootstrapWriteReason",
    "ledBootstrapWriteReason",
    "diskInventorySyncModeAvailability",
    "renderDiskInventorySyncControls",
  ], {
    state,
    document: { getElementById: () => null },
    currentPlatform: () => "core",
    ledButtons: [control("led-identify")],
    diskInventorySyncControls,
    diskInventorySyncButtons,
    clearMappingButton: control("clear-mapping"),
    importMappingsButton: control("import-mappings"),
    enclosureAliasEditButton: control("alias-edit"),
    enclosureAliasClear: control("alias-clear"),
    mappingForm: null,
    enclosureAliasForm: null,
    writePolicyNotice: { textContent: "", classList: classList(["hidden"]) },
    readUiAuthPanel: null,
    readUiAuthUsername: null,
    readUiAuthPassword: null,
    setStatus() {},
  });

  fns.renderDiskInventorySyncControls();
  assert.equal(multipathButton.disabled, false);
  assert.equal(fullButton.disabled, false);

  // Signing out locks disk-sync buttons immediately without requiring renderAll().
  fns.signOutReadUi();
  assert.equal(state.writePolicy.enabled, false);
  for (const button of diskInventorySyncButtons) {
    assert.equal(button.disabled, true);
    assert.equal(button.title, "Sign in to make changes.");
    assert.equal(button.getAttribute("aria-describedby"), "write-policy-notice");
  }

  // Re-enabling write policy unlocks disk-sync buttons again when SSH and grants allow it.
  fns.applyWritePolicy({ enabled: true, mode: "basic", reason: "" });
  for (const button of diskInventorySyncButtons) {
    assert.equal(button.disabled, false);
    assert.equal(button.getAttribute("aria-describedby"), null);
  }

  // Re-enabling write policy must not unlock buttons that are independently unavailable (SSH off).
  fns.applyWritePolicy({ enabled: false, mode: "basic", reason: "Sign in to make changes." });
  state.snapshot.sources.ssh.enabled = false;
  fns.applyWritePolicy({ enabled: true, mode: "basic", reason: "" });
  assert.equal(fullButton.disabled, true);
  assert.match(fullButton.title, /SSH is off/);
});
