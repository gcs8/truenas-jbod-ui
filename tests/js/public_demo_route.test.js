"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/app.js"), "utf8");
const BASE_TEMPLATE = fs.readFileSync(path.join(ROOT, "app/templates/base.html"), "utf8");
const { SKIP_REASON, currentSourceDemo } = require("./current_source_demo");

const PUBLIC_DEMO = currentSourceDemo();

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
  for (let index = bodyStart; index < APP_SOURCE.length; index += 1) {
    const character = APP_SOURCE[index];
    if (quote) {
      if (character === "\\") index += 1;
      else if (character === quote) quote = null;
      continue;
    }
    if (character === "'" || character === '"' || character === "`") {
      quote = character;
      continue;
    }
    if (character === "{") depth += 1;
    if (character === "}") {
      depth -= 1;
      if (depth === 0) return APP_SOURCE.slice(start, index + 1);
    }
  }
  assert.fail(`function ${name} must have a complete body`);
}

function loadFunction(name, context = {}) {
  const sandbox = vm.createContext({ ...context });
  vm.runInContext(`${functionSource(name)}\nthis.__loaded = ${name};`, sandbox, {
    filename: `${name}.behavior.js`,
  });
  return sandbox.__loaded;
}

test("live Storage Fabric link preserves the server-provided root path", () => {
  const sasFabricViewLink = {};
  const updateSasFabricViewLink = loadFunction("updateSasFabricViewLink", {
    bootstrap: { sasFabricViewUrl: "/truenas-jbod-ui/sas-fabric" },
    state: { snapshotMode: false },
    sasFabricViewLink,
    buildScopedUrl: (url) => `${url}?system_id=demo`,
  });

  updateSasFabricViewLink();

  assert.equal(sasFabricViewLink.href, "/truenas-jbod-ui/sas-fabric?system_id=demo");
});

test("snapshot SSH status preserves disabled, success, and captured failure states", () => {
  const snapshotSshStatus = loadFunction("snapshotSshStatus");

  assert.deepEqual(
    { ...snapshotSshStatus({ enabled: false, ok: true }) },
    { className: "status-chip snapshot", textContent: "SSH: off at capture" },
  );
  assert.deepEqual(
    { ...snapshotSshStatus({ enabled: true, ok: true }) },
    { className: "status-chip snapshot", textContent: "SSH: OK at capture" },
  );
  assert.deepEqual(
    { ...snapshotSshStatus({ enabled: true, ok: false }) },
    { className: "status-chip error", textContent: "SSH: error at capture" },
  );
});

test("main page links to the project logo in its static directory", () => {
  assert.ok(BASE_TEMPLATE.includes(`<link rel="icon" type="image/svg+xml" href="{{ url_for('static', path='logo.svg') }}">`));
  assert.deepEqual(fs.readFileSync(path.join(ROOT, "app/static/logo.svg")),
    fs.readFileSync(path.join(ROOT, "docs/images/logo.svg")));
});

test("generated public demo uses an inline favicon", { skip: PUBLIC_DEMO === null && SKIP_REASON }, () => {
  assert.match(PUBLIC_DEMO, /<link\s+rel="icon"\s+href="data:[^"]*">/);
});

const PUBLIC_DEMO_FABRIC_SOURCE = fs.readFileSync(
  path.join(ROOT, "app/static/public_demo_fabric.js"),
  "utf8",
);

function makeClassList(initial = []) {
  const names = new Set(initial);
  return {
    add: (...items) => items.forEach((item) => names.add(item)),
    remove: (...items) => items.forEach((item) => names.delete(item)),
    contains: (item) => names.has(item),
    toggle: (item, force) => {
      const next = force === undefined ? !names.has(item) : Boolean(force);
      if (next) names.add(item);
      else names.delete(item);
      return next;
    },
  };
}

function loadDemoFabricRoute({ initialHash = "" } = {}) {
  const windowListeners = new Map();
  const focusLog = [];
  const scrollLog = [];
  const topologyClicks = [];
  let releaseCalls = 0;

  const backLink = { href: "" };
  const refreshButton = {
    attrs: {},
    setAttribute(name, value) { this.attrs[name] = value; },
  };
  const page = {
    hidden: true,
    querySelectorAll: (selector) => (selector === "[data-fabric-back-link]" ? [backLink] : []),
    querySelector: (selector) => (selector === "#fabric-refresh-button" ? refreshButton : null),
  };
  const enclosure = { hidden: false };
  const open = {
    classList: makeClassList(),
    focus() { focusLog.push("open"); },
  };
  const systems = { value: "demo-core" };
  const shelves = { value: "enclosure:demo-enclosure-60" };
  const lanesButton = {
    classList: makeClassList(["active"]),
    attrs: { "aria-pressed": "true" },
    getAttribute(name) { return this.attrs[name] ?? null; },
    setAttribute(name, value) { this.attrs[name] = value; },
    focus() { focusLog.push("lanes"); },
  };
  const body = { classList: makeClassList() };
  const topologyButton = {
    classList: makeClassList(),
    attrs: { "aria-pressed": "false" },
    getAttribute(name) { return this.attrs[name] ?? null; },
    setAttribute(name, value) { this.attrs[name] = value; },
    click() {
      topologyClicks.push({
        pageHidden: page.hidden,
        enclosureHidden: enclosure.hidden,
        visibleWidth: page.hidden ? 0 : 1440,
      });
      body.classList.add("fabric-topology-mode");
    },
  };
  const byId = {
    "demo-storage-fabric": page,
    "demo-open-fabric": open,
    "system-select": systems,
    "enclosure-select": shelves,
    "fabric-mode-lanes": lanesButton,
    "fabric-mode-topology": topologyButton,
  };
  const document = {
    body,
    getElementById: (id) => byId[id] || null,
    querySelector: (selector) => (selector === "body > .app-shell" ? enclosure : null),
  };
  const location = { hash: initialHash };
  const history = {
    state: null,
    replaced: [],
    replaceState(state, title, url) {
      this.replaced.push(url);
      location.hash = url;
    },
  };
  const windowObj = {
    APP_BOOTSTRAP: {
      snapshot: { selected_system_id: "demo-core" },
      preloadedSasFabric: { system_id: "demo-core", selected_enclosure_id: "demo-enclosure-60" },
      preloadedSmartSummariesBySlot: {},
    },
    SasFabricTopology: {
      release() { releaseCalls += 1; },
    },
    addEventListener(type, handler) {
      if (!windowListeners.has(type)) windowListeners.set(type, []);
      windowListeners.get(type).push(handler);
    },
    scrollTo(x, y) { scrollLog.push([x, y]); },
  };
  const sandbox = vm.createContext({
    window: windowObj,
    document,
    location,
    history,
  });
  vm.runInContext(PUBLIC_DEMO_FABRIC_SOURCE, sandbox, { filename: "public_demo_fabric.js" });

  return {
    page,
    enclosure,
    body,
    open,
    systems,
    shelves,
    lanesButton,
    topologyButton,
    location,
    history,
    focusLog,
    scrollLog,
    topologyClicks,
    releaseCalls: () => releaseCalls,
    dispatch(type) {
      for (const handler of windowListeners.get(type) || []) handler();
    },
    enterTopology() {
      lanesButton.classList.remove("active");
      lanesButton.setAttribute("aria-pressed", "false");
      topologyButton.classList.add("active");
      topologyButton.setAttribute("aria-pressed", "true");
      body.classList.add("fabric-topology-mode");
    },
  };
}

test("public demo hides Storage Fabric by releasing Topology and clearing body mode, then re-renders at visible width on return", () => {
  const env = loadDemoFabricRoute();
  assert.equal(env.page.hidden, true);
  assert.equal(env.enclosure.hidden, false);
  assert.equal(env.releaseCalls(), 0);

  // Open Storage Fabric in default Lanes mode: Topology does not click/redraw.
  env.location.hash = "#demo-storage-fabric";
  env.dispatch("hashchange");
  assert.equal(env.page.hidden, false);
  assert.equal(env.enclosure.hidden, true);
  assert.equal(env.topologyClicks.length, 0);

  // Switch into Topology mode, then return to Enclosure.
  env.enterTopology();
  assert.equal(env.body.classList.contains("fabric-topology-mode"), true);

  env.location.hash = "#demo-open-fabric";
  env.dispatch("hashchange");
  assert.equal(env.page.hidden, true);
  assert.equal(env.enclosure.hidden, false);
  assert.equal(env.releaseCalls(), 1, "hiding #demo-storage-fabric releases SasFabricTopology");
  assert.equal(env.body.classList.contains("fabric-topology-mode"), false, "hiding strips fabric-topology-mode from body");
  assert.equal(env.focusLog.at(-1), "open");

  // Re-open #demo-storage-fabric while Topology is still the selected mode.
  env.location.hash = "#demo-storage-fabric";
  env.dispatch("hashchange");
  assert.equal(env.page.hidden, false);
  assert.equal(env.enclosure.hidden, true);
  assert.deepEqual(env.topologyClicks, [
    { pageHidden: false, enclosureHidden: true, visibleWidth: 1440 },
  ], "re-opening triggers Topology re-render after #demo-storage-fabric is visible");
  assert.equal(env.body.classList.contains("fabric-topology-mode"), true);
  assert.equal(env.focusLog.at(-1), "lanes");
  assert.deepEqual(env.scrollLog.at(-1), [0, 0]);

  // Navigating away via popstate on a non-matching shelf also releases Topology.
  env.shelves.value = "enclosure:demo-core-front";
  env.dispatch("popstate");
  assert.equal(env.page.hidden, true);
  assert.equal(env.releaseCalls(), 2);
  assert.equal(env.body.classList.contains("fabric-topology-mode"), false);
});

const SAS_FABRIC_VIEW_SOURCE = fs.readFileSync(
  path.join(ROOT, "app/static/sas_fabric_view.js"),
  "utf8",
);

test("public demo loaded at ?mode=topology defers Topology init until #demo-storage-fabric is visible", () => {
  const windowListeners = new Map();
  const attachCalls = [];
  const renderCalls = [];
  const mountCalls = [];
  let releaseCalls = 0;

  function makeStubElement(id) {
    const attrs = {};
    const listeners = new Map();
    return {
      id,
      innerHTML: "",
      textContent: "",
      value: "",
      title: "",
      hidden: false,
      disabled: false,
      inert: false,
      href: "",
      scrollTop: 0,
      scrollLeft: 0,
      dataset: {},
      className: "",
      style: { setProperty() {}, removeProperty() {} },
      classList: makeClassList(),
      options: [],
      getAttribute(name) { return Object.prototype.hasOwnProperty.call(attrs, name) ? attrs[name] : null; },
      setAttribute(name, value) { attrs[name] = String(value); },
      hasAttribute(name) { return Object.prototype.hasOwnProperty.call(attrs, name); },
      addEventListener(type, handler) {
        if (!listeners.has(type)) listeners.set(type, []);
        listeners.get(type).push(handler);
      },
      click() {
        for (const handler of listeners.get("click") || []) handler({ currentTarget: this, target: this });
      },
      closest() { return null; },
      querySelector() { return null; },
      querySelectorAll() { return []; },
      focus() {},
    };
  }

  const elements = new Map();
  const getEl = (id) => {
    if (!elements.has(id)) elements.set(id, makeStubElement(id));
    return elements.get(id);
  };

  const page = getEl("demo-storage-fabric");
  page.hidden = true;
  const enclosure = makeStubElement("app-shell");
  enclosure.hidden = false;
  const backLink = getEl("fabric-back-button");
  const refreshButton = getEl("fabric-refresh-button");
  page.querySelectorAll = (selector) => (selector === "[data-fabric-back-link]" ? [backLink] : []);
  page.querySelector = (selector) => (selector === "#fabric-refresh-button" ? refreshButton : null);

  const systems = getEl("system-select");
  systems.value = "demo-core";
  const shelves = getEl("enclosure-select");
  shelves.value = "enclosure:demo-enclosure-60";

  const mapPanel = getEl("fabric-map-panel");
  mapPanel.closest = (selector) => (selector === "[hidden]" && page.hidden ? page : null);
  Object.defineProperty(mapPanel, "clientWidth", {
    get() { return page.hidden ? 0 : 1440; },
  });

  const modeButtons = ["lanes", "impact", "trace", "disk", "topology"].map((mode) => {
    const btn = getEl(`fabric-mode-${mode}`);
    btn.dataset = { fabricMode: mode };
    btn.setAttribute("aria-pressed", mode === "lanes" ? "true" : "false");
    if (mode === "lanes") btn.classList.add("active");
    return btn;
  });
  const topologyButton = getEl("fabric-mode-topology");

  const body = { classList: makeClassList() };
  const document = {
    body,
    activeElement: null,
    baseURI: "http://example.test/demo/",
    getElementById: (id) => getEl(id),
    querySelector: (selector) => (selector === "body > .app-shell" ? enclosure : null),
    querySelectorAll(selector) {
      if (selector === "[data-fabric-mode]") return modeButtons;
      if (selector === "[data-fabric-back-link]") return [backLink];
      return [];
    },
    addEventListener() {},
  };

  const fabric = {
    available: true,
    platform: "core",
    system_id: "demo-core",
    selected_enclosure_id: "demo-enclosure-60",
    controllers: [],
    paths: [],
    expanders: [],
    enclosures: [],
    nodes: [],
    links: [],
    traces: [],
    aliases: [],
    warnings: [],
    sources: {},
    raw: {},
  };
  const snapshot = {
    selected_system_id: "demo-core",
    selected_enclosure_id: "demo-enclosure-60",
    systems: [{ id: "demo-core", label: "Demo" }],
    enclosures: [{ id: "demo-enclosure-60", label: "Demo 60" }],
    slots: [],
  };

  const location = {
    search: "?mode=topology",
    hash: "",
    pathname: "/demo/",
    href: "http://example.test/demo/?mode=topology",
    origin: "http://example.test",
  };
  const history = {
    state: null,
    replaceState(_state, _title, url) {
      location.hash = url;
    },
  };
  const windowObj = {
    location,
    history,
    innerHeight: 900,
    scrollX: 0,
    scrollY: 0,
    scrollTo() {},
    requestAnimationFrame(cb) { cb(); },
    TnjUiShared: require("../../app/static/ui_shared_helpers"),
    APP_BOOTSTRAP: {
      snapshot,
      preloadedSasFabric: fabric,
      preloadedSmartSummariesBySlot: {},
    },
    SasFabricTopology: {
      attach(...args) { attachCalls.push({ pageHidden: page.hidden, args }); },
      render(_payload, options) {
        renderCalls.push({ pageHidden: page.hidden, width: options.width, height: options.height });
        return '<div class="fabric-topology"></div>';
      },
      mount() { mountCalls.push({ pageHidden: page.hidden }); },
      release() { releaseCalls += 1; },
      inspectorDetail() { return null; },
    },
    addEventListener(type, handler) {
      if (!windowListeners.has(type)) windowListeners.set(type, []);
      windowListeners.get(type).push(handler);
    },
  };

  const dispatch = (type) => {
    for (const handler of windowListeners.get(type) || []) handler({ persisted: false });
  };

  const sandbox = vm.createContext({
    URLSearchParams,
    URL,
    console,
    setTimeout,
    clearTimeout,
    AbortSignal,
    AbortController,
    HTMLInputElement: class {},
    HTMLFormElement: class {},
    HTMLSelectElement: class {},
    HTMLDetailsElement: class {},
    Element: class {},
    fetch: () => new Promise(() => {}),
    window: windowObj,
    document,
    location,
    history,
  });

  vm.runInContext(PUBLIC_DEMO_FABRIC_SOURCE, sandbox, { filename: "public_demo_fabric.js" });
  vm.runInContext(SAS_FABRIC_VIEW_SOURCE, sandbox, { filename: "sas_fabric_view.js" });

  // 1. Immediately after load while #demo-storage-fabric is hidden: deferred.
  assert.equal(page.hidden, true);
  assert.equal(enclosure.hidden, false);
  assert.equal(body.classList.contains("fabric-topology-mode"), false);
  assert.equal(attachCalls.length, 0);
  assert.equal(renderCalls.length, 0);
  assert.equal(mountCalls.length, 0);
  assert.equal(topologyButton.getAttribute("aria-pressed"), "true");
  assert.equal(topologyButton.classList.contains("active"), true);

  // 2. Open #demo-storage-fabric: attaches and renders at first visible dimensions.
  location.hash = "#demo-storage-fabric";
  dispatch("hashchange");
  assert.equal(page.hidden, false);
  assert.equal(enclosure.hidden, true);
  assert.equal(body.classList.contains("fabric-topology-mode"), true);
  assert.equal(attachCalls.length, 1);
  assert.equal(attachCalls[0].pageHidden, false);
  assert.deepEqual(renderCalls, [{ pageHidden: false, width: 1440, height: 900 * 0.78 }]);
  assert.equal(mountCalls.length, 1);

  // 3. Return to Enclosure, then re-open #demo-storage-fabric.
  const releaseBeforeHide = releaseCalls;
  location.hash = "#demo-open-fabric";
  dispatch("hashchange");
  assert.equal(page.hidden, true);
  assert.equal(enclosure.hidden, false);
  assert.equal(body.classList.contains("fabric-topology-mode"), false);
  assert.equal(releaseCalls, releaseBeforeHide + 1);

  location.hash = "#demo-storage-fabric";
  dispatch("hashchange");
  assert.equal(page.hidden, false);
  assert.equal(enclosure.hidden, true);
  assert.equal(body.classList.contains("fabric-topology-mode"), true);
  assert.equal(attachCalls.length, 1);
  assert.deepEqual(renderCalls, [
    { pageHidden: false, width: 1440, height: 900 * 0.78 },
    { pageHidden: false, width: 1440, height: 900 * 0.78 },
  ]);
  assert.equal(mountCalls.length, 2);
});
