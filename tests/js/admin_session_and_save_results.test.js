"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const REPO_ROOT = path.resolve(__dirname, "../..");
const SCRIPT_PATH = path.join(REPO_ROOT, "admin_service/static/admin.js");
const SOURCE = fs.readFileSync(SCRIPT_PATH, "utf8");
const TEMPLATE = fs.readFileSync(path.join(REPO_ROOT, "admin_service/templates/index.html"), "utf8");
const ROUTES = fs.readFileSync(path.join(REPO_ROOT, "admin_service/routes.py"), "utf8");
const TRANSPORT_ROUTES = fs.readFileSync(path.join(REPO_ROOT, "admin_service/transport_routes.py"), "utf8");
const MAIN = fs.readFileSync(path.join(REPO_ROOT, "admin_service/route_support.py"), "utf8");

function functionSource(name) {
  const start = SOURCE.search(new RegExp(`^  (?:async )?function ${name}\\(`, "m"));
  assert.notEqual(start, -1, `function ${name} must exist`);
  const next = SOURCE.slice(start + 3).search(/^  (?:async )?function |^  const [A-Z_]+ = /m);
  return SOURCE.slice(start, next < 0 ? undefined : start + 3 + next);
}

function constantSource(name) {
  const start = SOURCE.search(new RegExp(`^  const ${name} = `, "m"));
  assert.notEqual(start, -1, `constant ${name} must exist`);
  const end = SOURCE.indexOf("\n", start);
  return SOURCE.slice(start, end);
}

function loadFunctions(names, bindings = {}, constants = []) {
  const context = vm.createContext({
    console,
    URL,
    URLSearchParams,
    Date,
    setTimeout,
    clearTimeout,
    AbortController,
    ...bindings,
  });
  const snippets = [...constants.map(constantSource), ...names.map(functionSource)];
  vm.runInContext(
    `${snippets.join("\n")}\nglobalThis.__tested = { ${names.join(", ")} };`,
    context,
    { filename: "admin.js" }
  );
  return context.__tested;
}

class FakeClassList {
  constructor(initial = []) {
    this.names = new Set(initial);
  }

  add(...names) {
    names.forEach((name) => this.names.add(name));
  }

  remove(...names) {
    names.forEach((name) => this.names.delete(name));
  }

  toggle(name, force) {
    const enabled = force === undefined ? !this.names.has(name) : Boolean(force);
    if (enabled) {
      this.names.add(name);
    } else {
      this.names.delete(name);
    }
    return enabled;
  }

  contains(name) {
    return this.names.has(name);
  }
}

class FakeElement {
  constructor(props = {}) {
    this.value = "";
    this.checked = false;
    this.disabled = false;
    this.textContent = "";
    this.title = "";
    this.href = "";
    this.classList = new FakeClassList(props.classes || []);
    this.children = [];
    this.listeners = new Map();
    Object.assign(this, props);
    delete this.classes;
  }

  addEventListener(name, listener) {
    const listeners = this.listeners.get(name) || [];
    listeners.push(listener);
    this.listeners.set(name, listeners);
  }

  click() {
    (this.listeners.get("click") || []).forEach((listener) => listener({ target: this }));
  }

  appendChild(node) {
    this.children.push(node);
    return node;
  }

  append(...nodes) {
    nodes.forEach((node) => {
      if (typeof node === "string") {
        this.textContent += node;
      } else {
        this.children.push(node);
      }
    });
  }

  replaceChildren(...nodes) {
    this.children = nodes.filter((node) => typeof node !== "string");
    this.textContent = nodes.map((node) => (typeof node === "string" ? node : node.textContent)).join("");
  }

  get text() {
    return `${this.textContent}${this.children.map((child) => `[${child.textContent}]`).join("")}`;
  }
}

function fakeDocument(buttons = []) {
  return {
    createElement: (tagName) => new FakeElement({ tagName: tagName.toUpperCase() }),
    querySelectorAll: (selector) => (selector === "button:not(.admin-view-button)" ? buttons : []),
  };
}

function sparseElements(values = {}) {
  return new Proxy(values, { get: (target, property) => target[property] ?? null });
}

const MAINTENANCE_FUNCTIONS = [
  "maintenanceKeys",
  "serviceName",
  "describeServices",
  "createServiceActionButton",
  "describeMaintenanceOutcome",
  "renderMaintenanceResult",
  "capitalize",
  "renderSaveResult",
];

const SESSION_FUNCTIONS = [
  "sessionRemainingMs",
  "formatClockTime",
  "formatCountdown",
  "describeAutoStopDuration",
  "markAdminStopped",
  "syncSessionBanner",
  "fetchOrReportStopped",
  "fetchWithTimeout",
  "requestTimeoutError",
];

const SESSION_CONSTANTS = ["SESSION_WARNING_MS", "ADMIN_START_COMMAND", "DEFAULT_REQUEST_TIMEOUT_MS"];

// Save results offer the restart in place.

test("a save response that needs a restart renders a Restart main UI button and updates the runtime card state", () => {
  const runtimeActions = [];
  let runtimeRenders = 0;
  const state = { runtime: { containers: [] } };
  const { renderSaveResult } = loadFunctions(MAINTENANCE_FUNCTIONS, {
    state,
    document: fakeDocument(),
    renderRuntimeCards: () => { runtimeRenders += 1; },
    runRuntimeAction: (key, action) => {
      runtimeActions.push([key, action]);
      return Promise.resolve(true);
    },
    confirmRuntimeAction: (key, action) => {
      runtimeActions.push([key, action]);
      return Promise.resolve(true);
    },
  });
  const result = new FakeElement();
  const runtime = { containers: [{ key: "ui", label: "Main UI", restart_required: true }] };

  renderSaveResult(result, "Saved. The main UI needs a restart to apply this.", {
    detail: "Saved. The main UI needs a restart to apply this.",
    restart_required: ["ui"],
    runtime,
  });

  assert.equal(result.textContent, "Saved. The main UI needs a restart to apply this. ");
  assert.equal(result.children.length, 1);
  assert.equal(result.children[0].textContent, "Restart main UI now");
  assert.equal(state.runtime, runtime);
  assert.equal(runtimeRenders, 1);
  result.children[0].click();
  assert.deepEqual(runtimeActions, [["ui", "restart"]]);
  const readOnly = new FakeElement();
  renderSaveResult(readOnly, "Saved.", { runtime: { mode: "kubernetes", available: false }, restart_required: ["ui"] });
  assert.equal(readOnly.children.length, 0);
});

test("a save response without restart_required renders plain text and leaves runtime state alone", () => {
  const state = { runtime: { containers: [{ key: "ui" }] } };
  const { renderSaveResult } = loadFunctions(MAINTENANCE_FUNCTIONS, {
    state,
    document: fakeDocument(),
    renderRuntimeCards: () => assert.fail("runtime cards must not re-render without a runtime payload"),
    runRuntimeAction: () => assert.fail("no restart should be offered"),
  });
  const result = new FakeElement();

  renderSaveResult(result, "Deleted custom profile Lab.", { detail: "Deleted custom profile Lab." });

  assert.equal(result.text, "Deleted custom profile Lab.");
  assert.equal(state.runtime.containers.length, 1);
});

test("every save, delete, and timing result goes through renderSaveResult and nothing user-facing says read UI", () => {
  for (const name of ["createSystem", "saveRuntimeBehaviorSettings", "deleteCustomProfile"]) {
    assert.match(functionSource(name), /renderSaveResult\(/, `${name} should render its result through renderSaveResult`);
  }
  assert.ok((SOURCE.match(/renderSaveResult\(/g) || []).length >= 6);
  for (const [label, text] of [
    ["admin.js", SOURCE],
    ["index.html", TEMPLATE],
    ["routes.py", ROUTES],
    ["transport_routes.py", TRANSPORT_ROUTES],
  ]) {
    assert.doesNotMatch(text, /read ui/i, `${label} must say main UI`);
  }
  // The SSH key and TLS handlers live in transport_routes.py; the sweep must read them.
  assert.match(TRANSPORT_ROUTES, /The saved bundle could not be checked against this host\./);
  assert.match(TEMPLATE, /Saved systems appear after the main UI next handles a page or API request\./);
  assert.match(ROUTES, /The main UI needs a restart to apply this\./);
  assert.match(ROUTES, /The main UI applies it when it next handles a page or API request; /);
  assert.match(ROUTES, /"no restart needed\."/);
});

// Auto-stop is announced before and after it happens.

test("countdown reads as one auto-stop line and Stays running without an expiry", () => {
  const expiresAt = new Date(Date.now() + 42 * 60 * 1000 + 10 * 1000).toISOString();
  const { formatCountdown } = loadFunctions(
    SESSION_FUNCTIONS,
    { state: { admin: { expires_at: expiresAt } }, elements: sparseElements(), document: fakeDocument() },
    SESSION_CONSTANTS
  );
  assert.match(formatCountdown(), /^Auto-stops in 42m (09|10)s \(.+\)$/);

  const { formatCountdown: noExpiry } = loadFunctions(
    SESSION_FUNCTIONS,
    { state: { admin: { expires_at: null } }, elements: sparseElements(), document: fakeDocument() },
    SESSION_CONSTANTS
  );
  assert.equal(noExpiry(), "Stays running");
  assert.equal((TEMPLATE.match(/class="hero-stat"/g) || []).length, 4);
  assert.doesNotMatch(TEMPLATE, /admin-started-at|admin-expires-at/);
  assert.match(TEMPLATE, /id="admin-session-banner"/);
});

test("five minutes before auto-stop a sticky warning banner asks the user to save", () => {
  const banner = new FakeElement({ classes: ["hidden"] });
  const state = { admin: { expires_at: new Date(Date.now() + 5 * 60 * 1000 - 1000).toISOString() }, sessionStopped: false };
  const { syncSessionBanner } = loadFunctions(
    SESSION_FUNCTIONS,
    { state, elements: sparseElements({ sessionBanner: banner }), document: fakeDocument() },
    SESSION_CONSTANTS
  );

  syncSessionBanner();

  assert.equal(banner.textContent, "This admin session stops in 5 minutes. Save your work.");
  assert.ok(banner.classList.contains("is-warning"));
  assert.ok(!banner.classList.contains("hidden"));
  assert.equal(state.sessionStopped, false);
});

test("at the auto-stop time the banner warns but the clock alone does not declare admin stopped", () => {
  // #418: the browser clock cannot observe the sidecar stopping, so buttons stay
  // live until a request actually fails after the deadline.
  const banner = new FakeElement({ classes: ["hidden"] });
  const countdown = new FakeElement();
  const buttons = [new FakeElement(), new FakeElement()];
  const state = {
    admin: { expires_at: new Date(Date.now() - 1000).toISOString(), auto_stop_seconds: 3600 },
    sessionStopped: false,
    countdownTimerId: 7,
  };
  const { syncSessionBanner } = loadFunctions(
    SESSION_FUNCTIONS,
    {
      state,
      elements: sparseElements({ sessionBanner: banner, countdown }),
      document: fakeDocument(buttons),
      window: { clearInterval() {} },
    },
    SESSION_CONSTANTS
  );

  syncSessionBanner();

  assert.equal(
    banner.textContent,
    "The auto-stop time has passed. If saving stops working, run docker compose up -d enclosure-admin, then reload this page."
  );
  assert.equal(banner.children[0].tagName, "CODE");
  assert.ok(banner.classList.contains("is-warning"));
  assert.ok(!banner.classList.contains("hidden"));
  assert.equal(state.sessionStopped, false);
  assert.equal(state.countdownTimerId, 7);
  assert.ok(buttons.every((button) => !button.disabled));
});

test("once a request fails after the expiry the banner explains how to start admin again and every action button is disabled", () => {
  const banner = new FakeElement({ classes: ["hidden"] });
  const countdown = new FakeElement();
  const buttons = [new FakeElement(), new FakeElement()];
  const state = {
    admin: { expires_at: new Date(Date.now() - 1000).toISOString(), auto_stop_seconds: 3600 },
    sessionStopped: false,
    countdownTimerId: 7,
  };
  let cleared = null;
  const { markAdminStopped } = loadFunctions(
    SESSION_FUNCTIONS,
    {
      state,
      elements: sparseElements({ sessionBanner: banner, countdown }),
      document: fakeDocument(buttons),
      window: { clearInterval: (id) => { cleared = id; } },
    },
    SESSION_CONSTANTS
  );

  markAdminStopped();

  assert.equal(
    banner.textContent,
    "Admin has stopped (it stops itself after 1 hour). To start it again run docker compose up -d enclosure-admin, then reload this page."
  );
  assert.equal(banner.children[0].tagName, "CODE");
  assert.ok(banner.classList.contains("is-error"));
  assert.equal(countdown.textContent, "Stopped");
  assert.equal(state.sessionStopped, true);
  assert.equal(cleared, 7);
  assert.ok(buttons.every((button) => button.disabled));
});

test("the stop banner leaves the duration out when the timer value is missing or odd", () => {
  for (const [seconds, expected] of [
    [0, "Admin has stopped. To"], [undefined, "Admin has stopped. To"], ["", "Admin has stopped. To"],
    ["abc", "Admin has stopped. To"], [-60, "Admin has stopped. To"],
    [5400, "Admin has stopped (it stops itself after 90 minutes). To"],
  ]) {
    const banner = new FakeElement({ classes: ["hidden"] });
    const { markAdminStopped } = loadFunctions(
      SESSION_FUNCTIONS,
      {
        state: { admin: { auto_stop_seconds: seconds }, sessionStopped: false },
        elements: sparseElements({ sessionBanner: banner }),
        document: fakeDocument(),
      },
      SESSION_CONSTANTS
    );
    markAdminStopped();
    assert.ok(banner.textContent.startsWith(expected), `${seconds}: ${banner.textContent}`);
  }
});

test("a network failure after the expiry marks admin stopped; before the expiry it is just an error", async () => {
  const build = (expiresAt) => {
    const banner = new FakeElement({ classes: ["hidden"] });
    const state = { admin: { expires_at: expiresAt }, sessionStopped: false, countdownTimerId: null };
    const { fetchOrReportStopped } = loadFunctions(
      SESSION_FUNCTIONS,
      {
        state,
        elements: sparseElements({ sessionBanner: banner }),
        document: fakeDocument(),
        fetch: () => Promise.reject(new TypeError("Failed to fetch")),
      },
      SESSION_CONSTANTS
    );
    return { state, banner, fetchOrReportStopped };
  };

  const expired = build(new Date(Date.now() - 1000).toISOString());
  await assert.rejects(() => expired.fetchOrReportStopped("/api/admin/state"), TypeError);
  assert.equal(expired.state.sessionStopped, true);
  assert.match(expired.banner.textContent, /^Admin has stopped/);

  const live = build(new Date(Date.now() + 30 * 60 * 1000).toISOString());
  await assert.rejects(() => live.fetchOrReportStopped("/api/admin/state"), TypeError);
  assert.equal(live.state.sessionStopped, false);
  assert.ok(live.banner.classList.contains("hidden"));
  assert.match(functionSource("fetchJson"), /fetchOrReportStopped\(/);
});

test("the one-second countdown tick shows the auto-stop warning on an idle page", () => {
  const banner = new FakeElement({ classes: ["hidden"] });
  const countdown = new FakeElement();
  const state = { admin: { expires_at: new Date(Date.now() + 4 * 60 * 1000).toISOString() }, sessionStopped: false };
  const { tickCountdown } = loadFunctions(
    [...SESSION_FUNCTIONS, "tickCountdown"],
    { state, elements: sparseElements({ sessionBanner: banner, countdown }), document: fakeDocument() },
    SESSION_CONSTANTS
  );

  for (let tick = 0; tick < 5; tick += 1) {
    tickCountdown();
  }

  assert.equal(banner.textContent, "This admin session stops in 4 minutes. Save your work.");
  assert.ok(!banner.classList.contains("hidden"));
  assert.ok(banner.classList.contains("is-warning"));

  state.admin.expires_at = new Date(Date.now() - 1000).toISOString();
  tickCountdown();

  assert.match(banner.textContent, /^The auto-stop time has passed\./);
});

test("a refresh that finds admin stopped leaves the Refresh button disabled", async () => {
  const refreshButton = new FakeElement();
  const banners = [];
  const state = {
    admin: { expires_at: new Date(Date.now() - 1000).toISOString(), auto_stop_seconds: 3600 },
    sessionStopped: false,
    countdownTimerId: null,
  };
  let functions = null;
  functions = loadFunctions(
    [...SESSION_FUNCTIONS, "runRefreshState"],
    {
      state,
      elements: sparseElements({ sessionBanner: new FakeElement({ classes: ["hidden"] }), refreshStateButton: refreshButton }),
      document: fakeDocument([refreshButton]),
      window: { clearInterval() {} },
      setBanner: (message, tone) => banners.push([message, tone]),
      fetchJson: async () => {
        functions.markAdminStopped();
        throw new TypeError("Failed to fetch");
      },
    },
    SESSION_CONSTANTS
  );

  await functions.runRefreshState({ quiet: true });

  assert.equal(state.sessionStopped, true);
  assert.equal(refreshButton.disabled, true);
  assert.match(banners[0][0], /^Unable to refresh admin state/);
});

function stoppedSessionState(extra = {}) {
  return {
    admin: { expires_at: new Date(Date.now() - 1000).toISOString(), auto_stop_seconds: 3600 },
    sessionStopped: false,
    countdownTimerId: null,
    ...extra,
  };
}

test("a profile builder render after admin stopped leaves Delete disabled", () => {
  const deleteButton = new FakeElement();
  const profile = { id: "custom-a", label: "Custom A", is_custom: true, reference_count: 0 };
  const state = stoppedSessionState({ loadedBuilderProfileId: profile.id });
  const draft = { rows: 1, columns: 1, slot_count: 1, ordering_preset: "source-layout", row_groups: [] };
  const functions = loadFunctions(
    [...SESSION_FUNCTIONS, "lockActionsIfStopped", "clearFieldError", "renderProfileBuilder", "profileReferenceCount", "describeProfileReferences"],
    {
      state,
      elements: sparseElements({
        sessionBanner: new FakeElement({ classes: ["hidden"] }),
        profileBuilderPreviewSummary: new FakeElement(),
        profileBuilderPreviewGrid: new FakeElement({ style: {} }),
        profileBuilderPreviewMeta: new FakeElement(),
        profileBuilderPreviewBadge: new FakeElement(),
        profileBuilderDeleteButton: deleteButton,
        profileBuilderBadge: new FakeElement(),
        profileBuilderOrdering: new FakeElement({ dataset: {} }),
        profileBuilderLayoutEditor: new FakeElement(),
      }),
      document: fakeDocument([deleteButton]),
      window: { clearInterval() {} },
      currentBuilderSourceProfile: () => profile,
      readProfileBuilderDraft: () => draft,
      resolveBuilderDraftLayout: () => ({ previewRows: [[1]], badge: "Draft", summary: "" }),
      applyProfilePreviewGeometry() {},
      buildProfilePreviewGeometry: () => ({}),
      renderProfilePreviewCells: () => "",
      escapeHtml: (value) => value,
      getProfileById: () => profile,
    },
    SESSION_CONSTANTS
  );

  functions.markAdminStopped();
  functions.renderProfileBuilder();

  assert.equal(deleteButton.disabled, true);
});

test("a system delete that finds admin stopped leaves Delete disabled", async () => {
  const deleteButton = new FakeElement();
  const system = { id: "system-a", label: "System A" };
  const state = stoppedSessionState({ selectedExistingSystemId: system.id });
  let functions = null;
  functions = loadFunctions(
    [...SESSION_FUNCTIONS, "deleteSelectedSystem", "captureAdminEditorOperation", "recordAdminEditorOutcome", "describeMutationFailure"],
    {
      state,
      elements: sparseElements({ sessionBanner: new FakeElement({ classes: ["hidden"] }), existingSystemDeleteButton: deleteButton }),
      document: fakeDocument([deleteButton]),
      window: { clearInterval() {} },
      confirmActionDialog: async () => true,
      getSystemById: () => system,
      historyRowCountForSystem: () => 0,
      setBanner() {},
      fetchJson: async () => {
        functions.markAdminStopped();
        throw new TypeError("Failed to fetch");
      },
    },
    SESSION_CONSTANTS
  );

  await functions.deleteSelectedSystem();

  assert.equal(state.sessionStopped, true);
  assert.equal(deleteButton.disabled, true);
});

test("a purge that finds admin stopped leaves Purge disabled", async () => {
  const purgeButton = new FakeElement();
  const state = stoppedSessionState({ historyPurgePending: false });
  let functions = null;
  functions = loadFunctions(
    [...SESSION_FUNCTIONS, "purgeOrphanedHistory"],
    {
      state,
      elements: sparseElements({
        sessionBanner: new FakeElement({ classes: ["hidden"] }),
        historyPurgeOrphanedButton: purgeButton,
        historyPurgeOrphanedResult: new FakeElement(),
      }),
      document: fakeDocument([purgeButton]),
      window: { clearInterval() {} },
      setBanner() {},
      fetchJson: async () => {
        functions.markAdminStopped();
        throw new TypeError("Failed to fetch");
      },
    },
    [...SESSION_CONSTANTS, "HISTORY_MAINTENANCE_TIMEOUT_MS"]
  );

  await functions.purgeOrphanedHistory();

  assert.equal(state.sessionStopped, true);
  assert.equal(purgeButton.disabled, true);
});

test("Kubernetes auto-stop banners distinguish the deadline from an observed stop", () => {
  const sessionBanner = new FakeElement();
  const state = { admin: { expires_at: new Date(0).toISOString() }, runtime: { mode: "kubernetes" } };
  const { syncSessionBanner, markAdminStopped } = loadFunctions(SESSION_FUNCTIONS, {
    state, elements: sparseElements({ sessionBanner }), document: fakeDocument(),
  }, SESSION_CONSTANTS);
  syncSessionBanner();
  assert.match(sessionBanner.textContent, /time has passed.*Kubernetes normally restarts/);
  assert.ok(!state.sessionStopped);
  markAdminStopped();
  assert.match(sessionBanner.textContent, /stopped.*Kubernetes normally restarts.*reload/i);
  assert.doesNotMatch(sessionBanner.textContent, /docker/i);
});

test("runtime refresh replaces Docker controls with read-only health, then unknown without stale identity", () => {
  const runtimeCards = new FakeElement();
  let updates = 0;
  const runtimeDetail = { get textContent() { return this.value; }, set textContent(v) { this.value = v; updates++; } };
  const state = { runtimeActionPromises: new Map() };
  const { renderRuntimeCards } = loadFunctions([
    "renderRuntimeCards", "createRuntimeActionButton", "createRuntimeVersionRow", "renderRuntimeCardElement",
    "runtimeStatusClass", "runtimeVersionNoteClass", "formatRuntimeMetaValue",
  ], { state, elements: { runtimeCards, runtimeDetail }, document: {
    createElement: (tagName) => new FakeElement({ tagName, dataset: {} }),
  } });
  const text = (node) => [node.textContent, ...node.children.map(text)].join(" ");
  const ui = { key: "ui", label: "Main UI", can_start: true };
  state.runtime = { available: true, mode: "docker", containers: [{ ...ui, lifecycle_label: "Down", running: false }] };
  renderRuntimeCards();
  assert.match(text(runtimeCards), /Down.*Stopped.*Start/);
  assert.match(runtimeDetail.textContent, /controls are available/);
  // #1863: with managed settings the page must not advertise what the server refuses.
  state.admin = { config_managed: true };
  renderRuntimeCards();
  assert.match(runtimeDetail.textContent, /managed outside Admin.*where it is managed/);
  state.admin = {};
  state.runtime.containers = [{ key: "history", running: null, lifecycle_label: "Unknown" }];
  renderRuntimeCards();
  assert.doesNotMatch(text(runtimeCards), /Stopped|Down/);
  state.runtime = { mode: "docker", available: false, detail: "Docker did not respond.", containers: [] };
  renderRuntimeCards();
  assert.match(runtimeDetail.textContent, /Docker did not respond/);
  state.runtime = { available: false, mode: "kubernetes", pod: { name: "sample-0" },
    containers: [{ ...ui, lifecycle_label: "Up", running_version: "1.2.3", response_ms: 0 }] };
  renderRuntimeCards();
  const beforePoll = updates;
  renderRuntimeCards();
  assert.equal(updates, beforePoll);
  assert.match(runtimeDetail.textContent, /Kubernetes.*sample-0/);
  assert.doesNotMatch(runtimeDetail.textContent, /Docker|Namespace|Node/);
  assert.match(text(runtimeCards), /Up.*1\.2\.3.*0 ms/);
  assert.doesNotMatch(text(runtimeCards), /Start|Stop|Restart|Update/);
  state.runtime = { available: false, mode: "unknown", containers: [{ ...ui, lifecycle_label: "Unknown" }] };
  renderRuntimeCards();
  assert.match(text(runtimeCards), /Unknown/);
  assert.doesNotMatch(text(runtimeCards), /Down|Stopped|Start/);
  assert.doesNotMatch(runtimeDetail.textContent, /sample-0|Kubernetes/);
});

// #823: a reply that lands after the stop renders new cards and result
// buttons; none of them may come back clickable.
test("a timing save that resolves after admin stopped renders its cards and restart offer locked", async () => {
  const saveButton = new FakeElement();
  const result = new FakeElement();
  const cards = new FakeElement();
  const actions = [];
  let resolveSave = null;
  const state = stoppedSessionState({
    runtimeBehavior: { fields: [{ key: "interval", value: 30, writable: true }] },
    runtime: { available: true, containers: [] },
    runtimeActionPromises: new Map(),
    runtimeActionControllers: new Map(),
  });
  const functions = loadFunctions(
    [
      ...SESSION_FUNCTIONS, ...MAINTENANCE_FUNCTIONS,
      "saveRuntimeBehaviorSettings", "collectRuntimeBehaviorValues", "hasUnsavedRuntimeBehaviorChanges", "renderRuntimeBehaviorSettings",
      "renderRuntimeCards", "createRuntimeActionButton", "createRuntimeVersionRow", "renderRuntimeCardElement",
      "runtimeStatusClass", "runtimeVersionNoteClass", "formatRuntimeMetaValue", "runRuntimeAction",
    ],
    {
      state,
      elements: sparseElements({
        sessionBanner: new FakeElement({ classes: ["hidden"] }),
        runtimeBehaviorSaveButton: saveButton,
        runtimeBehaviorResult: result,
        runtimeBehaviorFields: new FakeElement({ querySelectorAll: () => [] }),
        runtimeBehaviorDetail: new FakeElement(),
        runtimeCards: cards,
        runtimeDetail: new FakeElement(),
      }),
      document: {
        ...fakeDocument([saveButton]),
        createElement: (tagName) => new FakeElement({ tagName: tagName.toUpperCase(), dataset: {} }),
      },
      window: { clearInterval() {} },
      setBanner() {},
      escapeHtml: String,
      runtimeBehaviorOwnerLabel: () => "Admin",
      fetchJson: () => new Promise((resolve) => { resolveSave = resolve; }),
      executeRuntimeAction: async (key, action) => {
        actions.push([key, action]);
        return true;
      },
      setRuntimeContainerPending() {},
    },
    SESSION_CONSTANTS
  );

  const saving = functions.saveRuntimeBehaviorSettings();
  functions.markAdminStopped();
  resolveSave({
    detail: "Timing saved.",
    runtime_behavior: { fields: [{ key: "interval", value: 30, writable: true }] },
    runtime: { available: true, containers: [{ key: "ui", label: "Main UI", can_stop: true, can_restart: true }] },
    restart_required: ["ui"],
  });
  await saving;

  const cardButtons = cards.children
    .flatMap((card) => card.children.flatMap((part) => part.children))
    .filter((node) => node.tagName === "BUTTON");
  assert.equal(cardButtons.length, 2);
  assert.ok(cardButtons.every((button) => button.disabled), "late card buttons stay locked");
  const offers = result.children.filter((node) => node.tagName === "BUTTON");
  assert.equal(offers.length, 1);
  assert.equal(offers[0].disabled, true, "the late restart offer stays locked");
  assert.equal(saveButton.disabled, true);

  // The registered card delegate and the offer both go through runRuntimeAction.
  await functions.runRuntimeAction("ui", "restart");
  assert.deepEqual(actions, [], "no container action starts after admin stopped");
});

test("after admin stopped, a later partial render cannot leave a button enabled", () => {
  const observers = [];
  class FakeMutationObserver {
    constructor(callback) {
      this.callback = callback;
      observers.push(this);
    }

    observe(target, options) {
      this.target = target;
      this.options = options;
    }
  }
  const buttons = [];
  const body = new FakeElement();
  const functions = loadFunctions(
    [...SESSION_FUNCTIONS, "lockActionsIfStopped"],
    {
      state: stoppedSessionState(),
      elements: sparseElements({ sessionBanner: new FakeElement({ classes: ["hidden"] }) }),
      document: { ...fakeDocument(buttons), body },
      window: { clearInterval() {} },
      MutationObserver: FakeMutationObserver,
    },
    SESSION_CONSTANTS
  );

  functions.markAdminStopped();
  functions.markAdminStopped();
  assert.equal(observers.length, 1, "one watcher for the stopped page");
  assert.equal(observers[0].target, body);
  assert.equal(observers[0].options.subtree, true);
  assert.equal(observers[0].options.childList, true);
  assert.deepEqual([...observers[0].options.attributeFilter], ["disabled"]);

  // A history scan, candidate list or TLS chip render adds an enabled button.
  const lateButton = new FakeElement();
  buttons.push(lateButton);
  observers[0].callback([]);
  assert.equal(lateButton.disabled, true);

  // Locked buttons are not written again, so the watcher does not wake itself.
  let writes = 0;
  buttons.push({
    get disabled() {
      return true;
    },
    set disabled(value) {
      writes += 1;
    },
  });
  observers[0].callback([]);
  assert.equal(writes, 0);
});

// Debug bundle exports never pause production by default.

test("debug bundle export defaults to not pausing services in the template, the state payload, and the route", () => {
  assert.match(TEMPLATE, /<input id="debug-export-stop-toggle" type="checkbox">/);
  assert.doesNotMatch(TEMPLATE, /debug-export-stop-toggle" type="checkbox" checked/);
  assert.equal((TEMPLATE.match(/Pause the main UI and history while exporting \(usually not needed\)/g) || []).length, 2);
  assert.equal((TEMPLATE.match(/Start them again afterwards/g) || []).length, 3);
  assert.match(MAIN, /"debug_stop_services": False/);
  assert.match(ROUTES, /export_debug_bundle\([\s\S]*?stop_services: bool = Query\(default=False\)/);
  assert.match(SOURCE, /elements\.debugExportStopToggle\.checked = Boolean\(state\.backupDefaults\.debug_stop_services\)/);
});

test("export and import results name services by label and only mention pauses that happened", () => {
  const runtimeActions = [];
  const { describeMaintenanceOutcome, renderMaintenanceResult } = loadFunctions(MAINTENANCE_FUNCTIONS, {
    state: { runtime: { containers: [{ key: "ui", label: "Main UI" }, { key: "history", label: "History" }] } },
    document: fakeDocument(),
    renderRuntimeCards: () => {},
    runRuntimeAction: (key, action) => {
      runtimeActions.push([key, action]);
      return Promise.resolve(true);
    },
    confirmRuntimeAction: (key, action) => {
      runtimeActions.push([key, action]);
      return Promise.resolve(true);
    },
  });

  const untouched = new FakeElement();
  renderMaintenanceResult(untouched, "Backup saved as tar.zst", describeMaintenanceOutcome({ stopped: "none", restarted: "none", failures: "" }));
  assert.equal(untouched.text, "Backup saved as tar.zst.");

  const recovered = new FakeElement();
  renderMaintenanceResult(recovered, "Backup saved as tar.zst", describeMaintenanceOutcome({ stopped: "ui,history", restarted: "ui,history", failures: "" }));
  assert.equal(recovered.text, "Backup saved as tar.zst. The main UI and the history collector were paused and started again.");

  const failed = new FakeElement();
  renderMaintenanceResult(failed, "Backup saved as tar.zst", describeMaintenanceOutcome({ stopped: "ui,history", restarted: "history", failures: "ui" }));
  assert.equal(failed.text, "Backup saved as tar.zst, but the main UI did not start again. [Start main UI]");
  failed.children[0].click();
  assert.deepEqual(runtimeActions, [["ui", "start"]]);

  const stillPaused = new FakeElement();
  renderMaintenanceResult(stillPaused, "Imported backup.tar.zst", describeMaintenanceOutcome({ stopped: ["ui"], restarted: [], failures: "" }));
  assert.equal(stillPaused.text, "Imported backup.tar.zst, but the main UI is still paused. [Start main UI]");
  assert.doesNotMatch(SOURCE, /Stopped: \$\{stopped\}/);
});

// IPMI / BMC-only systems get their own wording.

const BOOTSTRAP_FUNCTIONS = [
  "syncBootstrapFields",
  "bootstrapEnabledForSession",
  "platformSupportsBootstrap",
  "setupPlatformUsesBmcOnlyHost",
  "currentSetupPlatform",
  "refreshSudoersPreview",
  "renderSudoersPreview",
  "collectSudoersPreviewPayload",
  "recommendedSshUserForPlatform",
  "collectBootstrapSudoCommandPayload",
  "collectBootstrapSudoCommands",
  "collectSetupCommands",
  "unchangedRedactedSshCommands",
  "normalizeCommandText",
];

function bootstrapElements(platform) {
  return {
    setupPlatform: new FakeElement({ value: platform }),
    setupSshEnabled: new FakeElement({ checked: true }),
    setupBootstrapEnabled: new FakeElement({ checked: true }),
    setupBootstrapResult: new FakeElement(),
    setupBootstrapInstallSudo: new FakeElement({ checked: true }),
    setupBootstrapFields: new FakeElement(),
    setupBootstrapSudoersPanel: new FakeElement(),
    setupBootstrapSudoersPreview: new FakeElement(),
    setupBootstrapSudoersName: new FakeElement(),
    setupBootstrapSudoersDetail: new FakeElement(),
    setupSshUser: new FakeElement({ value: "jbodmap" }),
    setupSshCommands: new FakeElement(),
  };
}

test("an IPMI / BMC-only system says no host login is needed and hides the permission preview", async () => {
  const elements = bootstrapElements("ipmi");
  const tested = loadFunctions(
    BOOTSTRAP_FUNCTIONS,
    { elements, document: { querySelectorAll: () => [] }, state: {}, fetchJson: async () => assert.fail("no preview request for BMC-only") },
    ["BMC_ONLY_BOOTSTRAP_NOTE"]
  );

  tested.syncBootstrapFields();
  await tested.refreshSudoersPreview();

  const note = "This system is managed through its BMC. No host login is needed.";
  assert.equal(elements.setupBootstrapResult.textContent, note);
  assert.equal(elements.setupBootstrapSudoersDetail.textContent, note);
  assert.doesNotMatch(elements.setupBootstrapSudoersPreview.textContent, /ESXi/);
  assert.ok(elements.setupBootstrapSudoersPanel.classList.contains("hidden"));
});

test("an ESXi system keeps the ESXi wording and its permission preview", async () => {
  const elements = bootstrapElements("esxi");
  const tested = loadFunctions(
    BOOTSTRAP_FUNCTIONS,
    { elements, document: { querySelectorAll: () => [] }, state: {}, fetchJson: async () => ({}) },
    ["BMC_ONLY_BOOTSTRAP_NOTE"]
  );

  tested.syncBootstrapFields();
  await tested.refreshSudoersPreview();

  assert.match(elements.setupBootstrapResult.textContent, /VMware ESXi/);
  assert.match(elements.setupBootstrapSudoersDetail.textContent, /VMware ESXi/);
  assert.ok(!elements.setupBootstrapSudoersPanel.classList.contains("hidden"));
});

test("collecting a bootstrap payload names the BMC for ipmi and ESXi for esxi", () => {
  const load = (platform) => loadFunctions(
    ["collectBootstrapPayload", "platformSupportsBootstrap", "setupPlatformUsesBmcOnlyHost", "currentSetupPlatform"],
    {
      elements: sparseElements({ setupPlatform: new FakeElement({ value: platform }) }),
      bootstrapEnabledForSession: () => true,
      collectSetupPayload: () => ({ platform, ssh_enabled: true }),
    },
    ["BMC_ONLY_BOOTSTRAP_NOTE"]
  ).collectBootstrapPayload;

  assert.throws(() => load("ipmi")(), /This system is managed through its BMC\. No host login is needed\./);
  assert.throws(() => load("esxi")(), /VMware ESXi does not use/);
});

// SSH key mode never points at a key that does not exist.

test("with no SSH keys the form defaults to creating a key and leaves the path blank", () => {
  const { defaultKeyMode } = loadFunctions(["defaultKeyMode"], { state: { sshKeys: [] } });
  assert.equal(defaultKeyMode(), "generate");
  const { defaultKeyMode: withKeys } = loadFunctions(["defaultKeyMode"], { state: { sshKeys: [{ name: "id_truenas" }] } });
  assert.equal(withKeys(), "reuse");

  const keyPath = new FakeElement({ value: "/run/ssh/id_truenas" });
  const { applySelectedKey } = loadFunctions(["applySelectedKey", "normalizeKeyMode", "getSshKeyByName"], {
    state: { sshKeys: [] },
    elements: sparseElements({
      setupSshKeyPath: keyPath,
      setupSshKeyMode: new FakeElement({ value: "reuse" }),
      setupSshExistingKey: new FakeElement({ value: "" }),
    }),
  });
  applySelectedKey();
  assert.equal(keyPath.value, "");

  const resetSource = functionSource("resetSetupForm");
  assert.match(resetSource, /loadSetupSshKey\(null\)/);
  assert.match(functionSource("loadSetupSshKey"), /elements\.setupSshKeyMode\.value = defaultKeyMode\(\)/);
  assert.equal((SOURCE.match(/setupSshKeyMode\.value = defaultKeyMode\(\)/g) || []).length, 2);
});

test("saving with SSH enabled, reuse mode, and no key is refused before any request", async () => {
  const banners = [];
  let requests = 0;
  const createButton = new FakeElement();
  const { createSystem } = loadFunctions(["setupProblem", "setupValues", "createSystem"], {
    state: { sshKeys: [] },
    elements: sparseElements({
      setupSshKeyMode: new FakeElement({ value: "reuse" }),
      setupSshExistingKey: new FakeElement({ value: "" }),
      setupCreateButton: createButton,
      setupResult: new FakeElement(),
    }),
    collectSetupPayload: () => ({ label: "Box", truenas_host: "https://nas.example.test", ssh_enabled: true }),
    normalizeKeyMode: (value) => value,
    getSshKeyByName: () => null,
    showFieldError: (_result, _field, message) => banners.push([message, "error"]),
    setBanner: (message, tone) => banners.push([message, tone]),
    fetchJson: async () => { requests += 1; return {}; },
  });

  await createSystem();

  assert.deepEqual(banners, [["Choose or create an SSH key first.", "error"]]);
  assert.equal(requests, 0);
  assert.equal(createButton.disabled, false);
});

test("a draft that changed behind the secrets question is not sent", async () => {
  const banners = [];
  let requests = 0;
  const state = { sshKeys: [], loadedSystemId: "a", setupEditorGeneration: 1, setupDraftRevision: 1 };
  const { createSystem } = loadFunctions(["setupProblem", "setupValues", "createSystem"], {
    state,
    elements: sparseElements({
      setupSystemId: new FakeElement({ value: "a2" }),
      setupCreateButton: new FakeElement(),
      setupResult: new FakeElement(),
    }),
    secretFields: () => [],
    collectSetupPayload: () => ({ system_id: "a2", label: "Copy", truenas_host: "https://nas.example.test" }),
    normalizeKeyMode: (value) => value,
    syncApiSecretReentry: () => "API key",
    confirmActionDialog: async () => { state.setupDraftRevision += 1; return true; },
    setBanner: (message, tone) => banners.push([message, tone]),
    fetchJson: async () => { requests += 1; return {}; },
  });

  await createSystem();

  assert.equal(requests, 0);
  assert.match(banners[0][0], /changed while the question was open/);
});

// The first save of a system outside the systems list asks about credentials that Admin can't see (#2236).

for (const { name, system = {}, payload = {}, question = null } of [
  { name: "no API key", question: /Admin sees no API key for Primary\..*main UI/s },
  { name: "no API key, SSH without a password or key", payload: { ssh_enabled: true, ssh_key_path: undefined }, question: /no API key and no SSH password or key for/ },
  { name: "QuantaStor without a password", payload: { platform: "quantastor" }, question: /no API password for/ },
  { name: "Linux without a password or key", payload: { platform: "linux", ssh_enabled: true, ssh_key_path: "" }, question: /no SSH password or key for/ },
  { name: "Linux with a key", payload: { platform: "linux", ssh_enabled: true, ssh_key_path: "/run/ssh/id" } },
  { name: "a platform key that Admin can't see", system: { ssh_key_id: "reader" }, payload: { platform: "linux", ssh_enabled: true, ssh_key_path: undefined }, question: /no SSH password for/ },
  { name: "a platform key that Admin sees", system: { ssh_key_id: "shared" }, payload: { platform: "linux", ssh_enabled: true, ssh_key_path: undefined } },
  // The main UI may use its own SSH_PASSWORD or SSH_KEY_PATH instead of the path that Admin sees.
  { name: "a typed key path left for an empty key list", system: { ssh_key_path: "/run/ssh/custom", ssh_key_path_explicit: true }, payload: { platform: "linux", ssh_enabled: true, ssh_key_path: undefined }, question: /no SSH password or key for/ },
  { name: "an API key that is kept or typed", payload: { api_key: "kept" } },
  { name: "a system in the list", system: { in_systems_list: true } },
  { name: "a system of an older reply", system: { in_systems_list: undefined } },
]) {
  test(`first save, ${name}: ${question ? "asks and keeps the draft on Cancel" : "is sent at once"}`, async () => {
    const questions = [];
    let requests = 0;
    const saved = { id: "default", in_systems_list: false, ...system };
    const { createSystem } = loadFunctions(["setupProblem", "setupValues", "sshKeyOption", "getSshKeyByName", "unseenCredentials", "createSystem", "describeMutationFailure"], {
      state: { sshKeys: [{ source: "external", name: "shared" }], loadedSystemId: "default", setupEditorGeneration: 1, setupDraftRevision: 1 },
      elements: sparseElements({
        setupSystemId: new FakeElement({ value: "default" }),
        setupSshKeyMode: new FakeElement({ value: "none" }),
        setupCreateButton: new FakeElement(),
        setupResult: new FakeElement(),
      }),
      secretFields: () => [],
      collectSetupPayload: () => ({
        system_id: "default", label: "Primary", platform: "core", truenas_host: "https://nas.example.test",
        api_key: null, api_password: null, ssh_enabled: false, ssh_password: null, replace_existing: true, ...payload,
      }),
      normalizeKeyMode: (value) => value,
      setupPlatformUsesSshOnlyHost: () => false,
      getSystemById: (id) => (id === saved.id ? saved : null),
      syncApiSecretReentry: () => "",
      confirmActionDialog: async (_title, message) => { questions.push(message); return false; },
      setBanner() {},
      fetchJson: async () => { requests += 1; throw new Error("stop here"); },
    });

    await createSystem();

    assert.equal(questions.length, question ? 1 : 0);
    if (question) assert.match(questions[0], question);
    assert.equal(requests, question ? 0 : 1);
  });
}

// A rejected save keeps the draft.

test("a cross-origin rejection keeps the form draft and says so", async () => {
  const banners = [];
  const label = new FakeElement({ value: "Box" });
  const result = new FakeElement();
  const detail = "This page was opened at http://192.0.2.10:8082, but the admin service only accepts changes from http://nas.example.test:8082. Open the admin UI at http://nas.example.test:8082, or set ADMIN_PUBLIC_ORIGIN in .env to http://192.0.2.10:8082 and recreate the admin container.";
  const { createSystem } = loadFunctions(["setupProblem", "setupValues", "createSystem", "describeMutationFailure", "requireMutationResult", "validSystemSaveResult", "isNonEmptyString", "adminRequestError"], {
    state: {},
    elements: sparseElements({
      setupSystemLabel: label,
      setupResult: result,
      setupCreateButton: new FakeElement(),
      setupSshKeyMode: new FakeElement({ value: "none" }),
    }),
    secretFields: () => [],
    collectSetupPayload: () => ({ label: label.value, truenas_host: "https://nas.example.test", ssh_enabled: false }),
    syncApiSecretReentry: () => "",
    normalizeKeyMode: (value) => value,
    getSshKeyByName: () => null,
    setBanner: (message, tone) => banners.push([message, tone]),
    fetchJson: async () => {
      const error = new Error(detail);
      error.status = 403;
      throw error;
    },
    resetSetupForm: () => assert.fail("the draft must survive a rejected save"),
  });

  await createSystem();

  assert.equal(result.textContent, `System setup failed: ${detail} Your entries are still in the form.`);
  assert.equal(banners.at(-1)[1], "error");
  assert.equal(label.value, "Box");
  assert.doesNotMatch(functionSource("createSystem"), /resetSetupForm/);
});

// Profile delete knows about references up front.

test("a profile still used by systems disables Delete with a Used-by title and skips the confirm", async () => {
  const { describeProfileReferences } = loadFunctions(["describeProfileReferences"]);
  assert.equal(describeProfileReferences(1), "Used by 1 system");
  assert.equal(describeProfileReferences(3), "Used by 3 systems");
  assert.match(SOURCE, /profileBuilderDeleteButton\.disabled = !\(loadedProfile && loadedProfile\.is_custom\) \|\| referenceCount > 0/);
  assert.match(SOURCE, /profileBuilderDeleteButton\.title = referenceCount > 0 \? describeProfileReferences\(referenceCount\) : ""/);

  const banners = [];
  let confirms = 0;
  let requests = 0;
  const result = new FakeElement();
  const { deleteCustomProfile } = loadFunctions(
    ["deleteCustomProfile", "profileReferenceCount", "describeProfileReferences"],
    {
      state: { loadedBuilderProfileId: "lab-4x4" },
      elements: sparseElements({ profileBuilderResult: result }),
      getProfileById: () => ({ id: "lab-4x4", label: "Lab 4x4", is_custom: true, reference_count: 2 }),
      setBanner: (message, tone) => banners.push([message, tone]),
      confirmActionDialog: async () => { confirms += 1; return true; },
      fetchJson: async () => { requests += 1; return {}; },
    }
  );

  await deleteCustomProfile();

  assert.equal(result.textContent, "Lab 4x4 is used by 2 systems. Move them to another profile before deleting it.");
  assert.equal(banners.at(-1)[1], "error");
  assert.equal(confirms, 0);
  assert.equal(requests, 0);
});

// The origin link only appears when it goes somewhere else.

test("the admin origin link is hidden unless a configured address differs from the current one", () => {
  const run = (publicOrigin) => {
    const link = new FakeElement({ classes: ["hidden"] });
    const { updateAdminMeta } = loadFunctions(["updateAdminMeta"], {
      state: { admin: { public_origin: publicOrigin }, systems: [], profiles: [], currentAdminView: "builder" },
      elements: sparseElements({ adminOriginLink: link }),
      window: { location: { origin: "http://192.0.2.10:8082", pathname: "/" } },
      document: fakeDocument(),
      formatCountdown: () => "",
      syncSessionBanner: () => {},
      safeHttpUrl: () => "",
    });
    updateAdminMeta();
    return link;
  };

  assert.ok(run(null).classList.contains("hidden"));
  assert.ok(run("http://192.0.2.10:8082").classList.contains("hidden"));
  assert.ok(run("not an origin").classList.contains("hidden"));

  const shown = run("http://nas.example.test:8082");
  assert.ok(!shown.classList.contains("hidden"));
  assert.equal(shown.textContent, "Open at http://nas.example.test:8082");
  assert.equal(shown.href, "http://nas.example.test:8082/?view=builder");
  assert.doesNotMatch(TEMPLATE, /Open Another Admin Tab/);
  assert.match(TEMPLATE, /id="admin-origin-link" class="button ghost hidden"/);
  assert.match(MAIN, /def resolve_public_origin\(settings: AdminSettings, request: Request\) -> str \| None:/);
});

test("admin origin notice warns on unlisted hosts and mismatched public origins without hiding reads", () => {
  const run = (admin) => {
    const notice = new FakeElement({ classes: ["hidden"] });
    const { updateAdminMeta } = loadFunctions(["updateAdminMeta"], {
      state: { admin, systems: [], profiles: [], currentAdminView: "operations" },
      elements: sparseElements({ originNotice: notice }),
      window: { location: { origin: "http://wrong-host.example.test:8082", pathname: "/" } },
      document: fakeDocument(),
      formatCountdown: () => "",
      syncSessionBanner: () => {},
      safeHttpUrl: () => "",
    });
    updateAdminMeta();
    return notice;
  };

  const quiet = run({ public_origin: null, write_origin_notice: null });
  assert.ok(quiet.classList.contains("hidden"));

  const unlisted = run({
    public_origin: null,
    write_origin_notice: "Saving is blocked at wrong-host.example.test. Set ADMIN_ALLOWED_HOSTS=wrong-host.example.test.",
  });
  assert.ok(!unlisted.classList.contains("hidden"));
  assert.match(unlisted.textContent, /ADMIN_ALLOWED_HOSTS=wrong-host\.example\.test/);

  const mismatched = run({ public_origin: "https://admin.example.test", write_origin_notice: null });
  assert.ok(!mismatched.classList.contains("hidden"));
  assert.match(mismatched.textContent, /ADMIN_PUBLIC_ORIGIN=http:\/\/wrong-host\.example\.test:8082/);

  // The address Admin receives decides: the same one stays quiet, a proxy's other one warns.
  assert.ok(run({ accepted_origin: "http://wrong-host.example.test:8082" }).classList.contains("hidden"));
  const proxied = run({ accepted_origin: "http://wrong-host.example.test" });
  assert.ok(!proxied.classList.contains("hidden"));
  assert.match(proxied.textContent, /ADMIN_PUBLIC_ORIGIN=http:\/\/wrong-host\.example\.test:8082/);
});

test("env-backed system disables Delete with its explanation and blocks delete requests", async () => {
  const blockedSystem = {
    id: "default",
    label: "Primary",
    platform: "core",
    truenas_host: "https://env.example.test",
    from_env: true,
    delete_blocked_reason: "This system comes from .env (TRUENAS_HOST) and can't be deleted in Admin.",
  };
  const delBtn = new FakeElement();
  const histToggle = new FakeElement();
  const help = new FakeElement();
  const select = new FakeElement({ value: "default" });
  const list = new FakeElement();
  const defaultBadge = new FakeElement();
  const banners = [];
  let requests = 0;
  const { renderExistingSystems, deleteSelectedSystem } = loadFunctions(
    ["renderExistingSystems", "deleteSelectedSystem"],
    {
      state: {
        systems: [blockedSystem],
        defaultSystemId: "default",
        selectedExistingSystemId: "default",
        loadedSystemId: null,
      },
      elements: sparseElements({
        currentSystemsList: list,
        currentDefaultSystem: defaultBadge,
        existingSystemSelect: select,
        existingSystemDeleteButton: delBtn,
        existingSystemDeleteHistoryToggle: histToggle,
        existingSystemHelp: help,
      }),
      ensureExistingSystemSelection: () => {},
      getSystemById: (id) => (id === "default" ? blockedSystem : null),
      describeHistoryDeletion: () => "Also delete its history",
      isEditingLoadedSystem: () => false,
      renderExistingSystemCatalog: () => {},
      escapeHtml: (v) => String(v ?? ""),
      setBanner: (msg, tone) => banners.push([msg, tone]),
      fetchJson: async () => { requests += 1; return {}; },
    }
  );

  renderExistingSystems();
  assert.equal(delBtn.disabled, true);
  assert.equal(histToggle.disabled, true);
  assert.match(help.textContent, /TRUENAS_HOST/);

  await deleteSelectedSystem();
  assert.equal(requests, 0);
  assert.equal(banners.at(-1)[1], "error");
});
