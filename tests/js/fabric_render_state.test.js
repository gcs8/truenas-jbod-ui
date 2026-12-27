"use strict";

// Storage Fabric render-state contract: a render must not drop keyboard focus,
// scroll position, open panels, or an in-progress friendly-name draft, and the
// controls it emits must be real buttons that are not nested inside each other.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const SHARED_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/ui_shared_helpers.js"), "utf8");
const FABRIC_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/sas_fabric_view.js"), "utf8");

function functionSource(name) {
  const start = FABRIC_SOURCE.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `function ${name} must exist`);
  const bodyStart = FABRIC_SOURCE.indexOf("{", FABRIC_SOURCE.indexOf(")", start));
  let depth = 0;
  let quote = null;
  for (let index = bodyStart; index < FABRIC_SOURCE.length; index += 1) {
    const character = FABRIC_SOURCE[index];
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
    else if (character === "}") {
      depth -= 1;
      if (depth === 0) return FABRIC_SOURCE.slice(start, index + 1);
    }
  }
  assert.fail(`function ${name} must have a complete body`);
}

// Synthetic CORE fabric: 2 HBAs, 4 paths, 8 expanders, 4 backplane zones, 40 bays.
function buildFabric(slotCount = 40) {
  const nodes = [];
  const links = [];
  const traces = [];
  const controllers = [];
  const paths = [];
  const slots = [];
  const slotIds = Array.from({ length: slotCount }, (_, index) => index);
  const zoneOf = (slot) => Math.floor(slot / Math.ceil(slotCount / 4));
  nodes.push({ id: "host", kind: "host", label: "nas.example.test", status: "online", metrics: {}, related_slots: slotIds, raw: {} });
  for (let c = 0; c < 2; c += 1) {
    const controllerId = `controller:mpr${c}`;
    nodes.push({ id: controllerId, kind: "controller", label: `mpr${c}`, status: "online", metrics: { firmware: "16.00.12.00" }, related_slots: slotIds, raw: {}, raw_id: `mpr${c}` });
    controllers.push({ id: controllerId, name: `mpr${c}`, related_slots: slotIds });
    for (const pathState of ["active", "passive"]) {
      const pathId = `path:mpr${c}:${pathState}`;
      const pathSlots = slotIds.filter((slot) => (pathState === "active" ? slot % 2 === c : slot % 2 !== c));
      nodes.push({ id: pathId, kind: "path", label: `mpr${c} ${pathState}`, status: pathState, controller_id: controllerId, related_slots: pathSlots, metrics: { state: pathState }, raw: {} });
      paths.push({ id: pathId, controller: `mpr${c}`, state: pathState, slots: pathSlots, count: pathSlots.length });
      traces.push({ id: pathId, kind: "path", label: `mpr${c} ${pathState}`, slots: pathSlots, node_ids: ["host", controllerId, pathId], link_ids: [], metrics: { state: pathState }, evidence: [] });
      links.push({ id: `link:${controllerId}:${pathId}`, kind: "controller-path", source: controllerId, target: pathId, status: pathState, related_slots: pathSlots });
    }
    for (let e = 0; e < 4; e += 1) {
      const zoneSlots = slotIds.filter((slot) => zoneOf(slot) === e);
      nodes.push({ id: `expander:${c}:${e}`, kind: "expander", label: `5000000000000${c}${e}`, status: "online", controller_id: controllerId, related_slots: zoneSlots, metrics: { linked_phys: 36, num_phys: 36 }, raw: {} });
      nodes.push({ id: `mpr-enclosure:${c}:${e}`, kind: "mpr-enclosure", label: `enc-${c}-${e}`, status: "online", controller_id: controllerId, related_slots: zoneSlots, metrics: {}, raw: {} });
    }
  }
  for (let z = 0; z < 4; z += 1) {
    nodes.push({ id: `backplane:${z}`, kind: "backplane", label: `Backplane Zone ${z + 1}`, status: "online", related_slots: slotIds.filter((slot) => zoneOf(slot) === z), metrics: {}, raw: {} });
  }
  for (const slot of slotIds) {
    const c = slot % 2;
    const z = zoneOf(slot);
    slots.push({ slot, present: true, physical_location_known: true, device_name: `da${slot}`, serial: `SANITIZED-${String(slot).padStart(4, "0")}`, model: "SYNTH-HDD", size_human: "18 TB", pool_name: "tank", vdev_name: `raidz2-${z}` });
    nodes.push({ id: `bay:${slot}`, kind: "bay", label: `Bay ${String(slot).padStart(2, "0")}`, status: "online", related_slots: [slot], metrics: {}, raw: {} });
    traces.push({
      id: `bay:${slot}`,
      kind: "bay",
      label: `Bay ${String(slot).padStart(2, "0")}`,
      slots: [slot],
      node_ids: ["host", `controller:mpr${c}`, `path:mpr${c}:active`, `expander:${c}:${z}`, `mpr-enclosure:${c}:${z}`, `backplane:${z}`, `bay:${slot}`],
      link_ids: [],
      metrics: { device_name: `da${slot}`, path_states: [{ controller: `mpr${c}`, state: "active", device_name: `da${slot}` }] },
      evidence: ["inventory snapshot"],
    });
  }
  return {
    available: true,
    platform: "core",
    system_id: "demo",
    system_label: "nas.example.test",
    selected_enclosure_id: "enc-1",
    selected_enclosure_label: "Demo JBOD",
    nodes, links, traces, controllers, paths,
    expanders: [], enclosures: [], aliases: [], warnings: [], sources: {},
    raw: { fabric_kind: "core_sas" },
    snapshot: { slots },
  };
}

function attributePairs(selector) {
  return Array.from(selector.matchAll(/\[([\w-]+)="((?:[^"\\]|\\.)*)"\]/g))
    .map((match) => [match[1], match[2].replace(/\\(.)/g, "$1")]);
}

// Minimal element: innerHTML is a string; querySelectorAll scans the markup for
// opening tags carrying every [attr="value"] pair in the selector.
function makeElement(id, focusLog) {
  const element = {
    id,
    _innerHTML: "",
    innerHTMLWrites: 0,
    get options() {
      return Array.from(element.innerHTML.matchAll(/<option value="([^"]*)"[^>]*>([^<]*)<\/option>/g),
        ([, value, textContent]) => ({ value, textContent }));
    },
    get selectedIndex() {
      return this.options.findIndex((option) => option.value === this.value);
    },
    textContent: "",
    value: "",
    disabled: false,
    href: "",
    scrollTop: 0,
    scrollLeft: 0,
    dataset: {},
    classList: { toggle() {}, add() {}, remove() {} },
    closest() { return null; },
    querySelector() { return null; },
    // A rebuilt element starts unscrolled, so per-tag scroll offsets live on
    // the container and are cleared by every innerHTML write.
    regionScroll: new Map(),
    querySelectorAll(selector) {
      const pairs = attributePairs(selector);
      const present = Array.from(selector.matchAll(/\[([\w-]+)\]/g)).map((match) => match[1]);
      if (!pairs.length && !present.length) return [];
      return Array.from(element._innerHTML.matchAll(/<[a-z]+\b[^>]*>/g))
        .map((match) => match[0])
        .filter((tag) => pairs.every(([name, value]) => tag.includes(`${name}="${value}"`)))
        .filter((tag) => present.every((name) => tag.includes(` ${name}="`)))
        .map((tag) => ({
          tag,
          focus() { focusLog.push(tag); },
          setSelectionRange(start, end) { focusLog.push(`selection:${start}:${end}`); },
          getAttribute(name) {
            const match = tag.match(new RegExp(` ${name}="([^"]*)"`));
            return match ? match[1] : null;
          },
          get scrollLeft() { return element.regionScroll.get(tag)?.left || 0; },
          set scrollLeft(value) { element.regionScroll.set(tag, { ...element.regionScroll.get(tag), left: value }); },
          get scrollTop() { return element.regionScroll.get(tag)?.top || 0; },
          set scrollTop(value) { element.regionScroll.set(tag, { ...element.regionScroll.get(tag), top: value }); },
        }));
    },
    setAttribute() {},
    eventHandlers: new Map(),
    addEventListener(type, handler) { this.eventHandlers.set(type, handler); },
  };
  Object.defineProperty(element, "innerHTML", {
    get() { return element._innerHTML; },
    set(value) {
      element._innerHTML = value;
      element.innerHTMLWrites += 1;
      element.scrollTop = 0;
      element.scrollLeft = 0;
      element.regionScroll.clear();
    },
  });
  return element;
}

function loadFabricPage({ baseURI = "http://nas.example.test/sas-fabric", backLink = null, controlled = false, writePolicy = null, fabric = buildFabric() } = {}) {
  const elements = new Map();
  const handlers = new Map();
  const focusLog = [];
  const fetchLog = [];
  const replaceStateLog = [];
  const pending = [];
  const requests = [];
  const counters = { renders: 0 };
  class HTMLFormElement {}
  class HTMLInputElement {}
  class HTMLDetailsElement {}
  class Element {}
  const document = {
    baseURI,
    activeElement: null,
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, makeElement(id, focusLog));
      return elements.get(id);
    },
    body: { classList: { classes: new Set(), toggle(name, force) { if (force === undefined ? !this.classes.has(name) : force) this.classes.add(name); else this.classes.delete(name); } } },
    querySelectorAll(selector) {
      return selector === "[data-fabric-back-link]" && backLink ? [backLink] : [];
    },
    querySelector() { return null; },
    addEventListener(type, handler) {
      handlers.set(type, handler);
    },
  };
  const timers = [];
  const sandbox = vm.createContext({
    AbortSignal, DOMException, URLSearchParams, URL, TextEncoder, console, Date, Math, Number, String, Array, Object, Set, Map, WeakMap, JSON, Boolean, Error, Promise,
    encodeURIComponent,
    btoa: (value) => Buffer.from(value, "binary").toString("base64"),
    setTimeout,
    HTMLInputElement, HTMLFormElement, HTMLSelectElement: class {}, HTMLDetailsElement, Element,
    __counters: counters,
    fetch(url, options = {}) {
      fetchLog.push(String(url));
      if (controlled) {
        return new Promise((resolve, reject) => requests.push({
          url: String(url), options, reject,
          resolve(payload, status = 200, headers = {}) {
            resolve({
              ok: status < 400, status,
              headers: { get: (name) => headers[name] ?? null },
              json: async () => payload,
            });
          },
        }));
      }
      return new Promise((resolve) => {
        pending.push(() => resolve({ ok: true, status: 200, json: async () => ({ available: true, smart_health_status: "PASSED", temperature_c: 31 }) }));
      });
    },
    window: {
      location: { search: "", pathname: new URL(baseURI).pathname, href: baseURI, origin: new URL(baseURI).origin },
      history: { replaceState(_state, _title, url) { replaceStateLog.push(url); } },
      requestAnimationFrame(callback) { callback(); },
      setTimeout(callback, delay) { const id = timers.length + 1; timers.push({ id, callback, delay, cleared: false }); return id; },
      clearTimeout(id) { const timer = timers.find((t) => t.id === id); if (timer) timer.cleared = true; },
      scrollX: 0,
      scrollY: 0,
      SAS_FABRIC_BOOTSTRAP: {
        ...(controlled ? { writePolicy: writePolicy || { enabled: true, mode: "network" } } : {}),
        snapshot: { systems: [{ id: "demo", label: "nas.example.test" }], enclosures: [{ id: "enc-1", label: "Demo JBOD" }], selected_system_id: "demo", selected_enclosure_id: "enc-1", ...fabric.snapshot },
        fabric,
      },
    },
    document,
  });
  const source = FABRIC_SOURCE
    .replace("function render() {", "function render() { __counters.renders += 1;")
    .replace(/\}\)\(\);\s*$/, `
    window.__fabricTest = { state, elements, render, renderInspector, handleFabricActivation, refreshFabric, scopedUrl, syncLocation, applyFabric, applySnapshot, nodeMap, traceMap, slotByNumber, fabricViewCopy, formatKind, renderTraceSummaryButton, submitFabricReadUiSignIn, signOutFabricReadUi };
  })();`);
  vm.runInContext(SHARED_SOURCE.replace("typeof globalThis !== \"undefined\" ? globalThis : this", "window"), sandbox);
  vm.runInContext(source, sandbox);
  return {
    ...sandbox.window.__fabricTest,
    fabric, elements, handlers, focusLog, fetchLog, replaceStateLog, counters, document, timers,
    flushTimers() { timers.splice(0).forEach((t) => { if (!t.cleared) t.callback(); }); },
    HTMLInputElement, HTMLFormElement, HTMLDetailsElement, Element, requests,
    resolvePending() {
      pending.splice(0).forEach((resolve) => resolve());
      return new Promise((resolve) => setTimeout(resolve, 5));
    },
  };
}

function activationTarget(attribute, dataset, extra = {}) {
  const button = { dataset, ...extra };
  return { closest(selector) { return selector === `[${attribute}]` ? button : null; } };
}

test("activating a node re-focuses that node's card after the map is rebuilt", () => {
  const page = loadFabricPage();
  page.state.mode = "lanes";
  page.render();
  const mapPanel = page.elements.get("fabric-map-panel");
  page.document.activeElement = {
    getAttribute: (name) => (name === "data-fabric-node" ? "expander:0:1" : null),
    hasAttribute: (name) => name === "data-fabric-node",
    closest: (selector) => (selector.includes("#fabric-map-panel") ? mapPanel : null),
  };
  const writes = mapPanel.innerHTMLWrites;
  page.handleFabricActivation(activationTarget("data-fabric-node", { fabricNode: "expander:0:1" }));
  assert.equal(page.state.selectedNodeId, "expander:0:1");
  assert.ok(mapPanel.innerHTMLWrites > writes, "the lanes map is rebuilt on selection");
  assert.equal(page.focusLog.length, 1, "exactly one element receives focus after the render");
  assert.match(page.focusLog[0], /data-fabric-node="expander:0:1"/);
});

test("map and inspector scroll positions survive a render", () => {
  const page = loadFabricPage();
  page.state.mode = "lanes";
  page.render();
  const mapPanel = page.elements.get("fabric-map-panel");
  const inspector = page.elements.get("fabric-inspector-body");
  mapPanel.scrollTop = 240;
  inspector.scrollTop = 80;
  page.render();
  assert.equal(mapPanel.scrollTop, 240);
  assert.equal(inspector.scrollTop, 80);
});

test("an opened kernel-error panel stays open when the SMART summary arrives", async () => {
  const page = loadFabricPage();
  const controller = page.fabric.nodes.find((node) => node.id === "controller:mpr1");
  controller.metrics.kernel_diagnostics = {
    event_count: 3,
    error_count: 1,
    devices: ["da3"],
    recent_events: [
      { device: "da3", message: "synthetic error", severity: "error" },
      { device: "da3", message: "synthetic warning", severity: "warning" },
      { device: "da3", message: "synthetic info", severity: "info" },
    ],
  };
  page.state.mode = "disk";
  page.state.selectedTraceId = "bay:3";
  page.state.selectedDiskTraceId = "bay:3";
  page.render();
  const mapPanel = page.elements.get("fabric-map-panel");
  const keyMatch = mapPanel.innerHTML.match(/<details class="fabric-diagnostic-evidence[^>]*data-fabric-evidence-key="([^"]+)"/);
  assert.ok(keyMatch, "the evidence panel carries a key so its open state can be remembered");
  assert.doesNotMatch(mapPanel.innerHTML, /<details class="fabric-diagnostic-evidence[^>]*\sopen/);
  assert.equal(page.fetchLog.filter((url) => url.includes("/api/slots/3/smart")).length, 1, "selecting a bay starts one SMART fetch");

  const details = new page.HTMLDetailsElement();
  Object.assign(details, { open: true, dataset: { fabricEvidenceKey: keyMatch[1] }, matches: (selector) => selector === "[data-fabric-evidence-key]" });
  page.handlers.get("toggle")({ target: details });
  assert.ok(page.state.openEvidencePanels.has(keyMatch[1]));

  const renders = page.counters.renders;
  await page.resolvePending();
  assert.equal(page.counters.renders, renders + 1, "SMART arrival still re-renders when nothing is being edited");
  assert.match(mapPanel.innerHTML, /<details class="fabric-diagnostic-evidence[^>]*\sopen/);
});

test("friendly-name drafts survive a render and Escape cancels the editor", () => {
  const page = loadFabricPage();
  page.state.mode = "trace";
  page.render();
  page.handleFabricActivation(activationTarget("data-fabric-node", { fabricNode: "expander:0:1" }));
  page.handleFabricActivation(activationTarget("data-fabric-alias-edit", { fabricAliasEdit: "expander:0:1" }));
  assert.equal(page.state.aliasEditObjectId, "expander:0:1");
  const inspector = page.elements.get("fabric-inspector-body");
  assert.match(inspector.innerHTML, /data-fabric-alias-input[\s\S]*?value=""|value=""[\s\S]*?data-fabric-alias-input/);

  const input = new page.HTMLInputElement();
  Object.assign(input, { value: "Front shelf", dataset: { fabricAliasObject: "expander:0:1" }, matches: (selector) => selector === "[data-fabric-alias-input]" });
  page.handlers.get("input")({ target: input });
  page.render();
  assert.match(inspector.innerHTML, /value="Front shelf"/);

  const escapeTarget = new page.Element();
  escapeTarget.closest = (selector) => (selector === "[data-fabric-alias-form]" ? {} : null);
  let prevented = false;
  page.handlers.get("keydown")({ key: "Escape", target: escapeTarget, preventDefault() { prevented = true; } });
  assert.ok(prevented);
  assert.equal(page.state.aliasEditObjectId, null);
  assert.equal(page.state.aliasDraft, null);
  assert.doesNotMatch(inspector.innerHTML, /data-fabric-alias-input/);

  page.handleFabricActivation(activationTarget("data-fabric-alias-edit", { fabricAliasEdit: "expander:0:1" }));
  assert.equal(page.state.aliasDraft, null, "reopening the editor starts from the saved label, not the abandoned draft");
});

test("SMART arrival does not re-render while a friendly name is being edited", async () => {
  const page = loadFabricPage();
  page.state.mode = "disk";
  page.state.selectedTraceId = "bay:3";
  page.state.selectedDiskTraceId = "bay:3";
  page.render();
  assert.equal(page.fetchLog.filter((url) => url.includes("/api/slots/3/smart")).length, 1);
  page.handleFabricActivation(activationTarget("data-fabric-alias-edit", { fabricAliasEdit: "bay:3" }));
  const renders = page.counters.renders;
  await page.resolvePending();
  assert.equal(page.counters.renders, renders, "the editor is left alone until the user finishes");
});

test("slot overflow toggles and impact cards are siblings of their buttons, not nested controls", () => {
  const page = loadFabricPage();
  page.state.mode = "lanes";
  page.render();
  const lanes = page.elements.get("fabric-map-panel").innerHTML;
  assert.doesNotMatch(lanes, /role="button"/);
  assert.doesNotMatch(lanes, /tabindex="0"/);
  assert.match(lanes, /<\/button>\s*<button type="button" class="fabric-overflow-button" data-fabric-expand-slots="path:path:mpr0:active" aria-expanded="false">\+\d+<\/button>/);

  page.state.mode = "impact";
  page.state.selectedTraceId = "path:mpr0:active";
  page.render();
  const impact = page.elements.get("fabric-map-panel").innerHTML;
  assert.doesNotMatch(impact, /<article/);
  assert.match(impact, /<div class="fabric-impact-card[^"]*">\s*<button type="button" class="fabric-node-card fabric-impact-card-head" data-fabric-trace="path:mpr0:active">/);
});

test("the +N toggle expands the slot list in place without rebuilding the map", () => {
  const page = loadFabricPage();
  page.state.mode = "lanes";
  page.render();
  const mapPanel = page.elements.get("fabric-map-panel");
  const writes = mapPanel.innerHTMLWrites;
  const listElement = { textContent: "" };
  const cell = { dataset: { fabricSlotLimit: "16" }, querySelector: (selector) => (selector === "[data-fabric-slot-list]" ? listElement : null) };
  const attributes = {};
  const toggle = activationTarget("data-fabric-expand-slots", { fabricExpandSlots: "path:path:mpr0:active" }, {
    textContent: "",
    closest: (selector) => (selector === "[data-fabric-slot-cell]" ? cell : null),
    setAttribute(name, value) { attributes[name] = value; },
  });
  page.handleFabricActivation(toggle);
  assert.equal(mapPanel.innerHTMLWrites, writes, "no innerHTML rebuild for a list toggle");
  assert.ok(page.state.expandedSlotLists["path:path:mpr0:active"]);
  assert.equal(listElement.textContent.split(", ").length, 20, "all 20 active-path bays are listed once expanded");
  assert.equal(toggle.closest("[data-fabric-expand-slots]").textContent, "Show fewer");
  assert.equal(attributes["aria-expanded"], "true");
});

test("disk path cards show extra facts in a More details block instead of a hover-only tooltip", () => {
  const page = loadFabricPage();
  page.state.mode = "disk";
  page.state.selectedTraceId = "bay:3";
  page.render();
  const markup = page.elements.get("fabric-map-panel").innerHTML;
  assert.match(markup, /<\/(?:button|div)>\s*<details class="disk-path-card-details">\s*<summary>More details \(\d+\)<\/summary>/);
  const cardBodies = Array.from(markup.matchAll(/<button[^>]*class="disk-path-card [^"]*"[^>]*>([\s\S]*?)<\/button>/g)).map((match) => match[1]);
  assert.ok(cardBodies.length >= 4);
  assert.ok(cardBodies.every((body) => !body.includes("<details")), "the details block is never inside the card button");
  const titles = Array.from(markup.matchAll(/class="disk-path-card [^"]*"[^>]*title="([^"]*)"/g)).map((match) => match[1]);
  assert.ok(titles.length >= 4);
  assert.ok(titles.every((title) => title.split("\n").length <= 3), "tooltips are a short summary only");
});

test("visited related traces stay clickable", () => {
  const page = loadFabricPage();
  page.state.selectedTraceId = "bay:3";
  page.state.selectionTrail = [{ kind: "trace", id: "path:mpr1:active" }];
  const visited = page.renderTraceSummaryButton(page.fabric.traces.find((trace) => trace.id === "path:mpr1:active"));
  assert.doesNotMatch(visited, /disabled/);
  assert.match(visited, /data-fabric-trace="path:mpr1:active"/);
  assert.match(visited, /is-visited/);
  assert.match(visited, /\(visited\)/);
});

test("refresh fetches inventory and fabric together and the button does a cached refresh", () => {
  const page = loadFabricPage();
  page.fetchLog.length = 0;
  void page.refreshFabric(false);
  assert.deepEqual(
    page.fetchLog.map((url) => url.replace(/\?.*$/, "")),
    ["/api/inventory", "/api/sas-fabric"],
    "both requests start before either resolves",
  );
  assert.ok(page.fetchLog.every((url) => url.includes("force=false")));
  assert.match(FABRIC_SOURCE, /refreshButton\.addEventListener\("click", \(\) => \{\s*void refreshFabric\(false\);/);
  assert.match(functionSource("refreshFabric"), /Promise\.all\(\[/);
});

test("page and API URLs follow document.baseURI behind a path prefix", () => {
  const backLink = { href: "" };
  const page = loadFabricPage({ baseURI: "http://nas.example.test/jbod/sas-fabric", backLink });
  assert.equal(page.scopedUrl("/api/inventory"), "/jbod/api/inventory?system_id=demo&enclosure_id=enc-1");
  page.state.mode = "trace";
  page.syncLocation();
  assert.equal(page.replaceStateLog.at(-1), "/jbod/sas-fabric?system_id=demo&enclosure_id=enc-1&mode=trace");
  assert.equal(backLink.href, "/jbod/?system_id=demo&enclosure_id=enc-1");
});

test("node, trace, slot and copy lookups are cached per fabric object", () => {
  const page = loadFabricPage();
  assert.equal(page.nodeMap(page.fabric), page.nodeMap(page.fabric));
  assert.equal(page.traceMap(page.fabric), page.traceMap(page.fabric));
  assert.equal(page.fabricViewCopy(page.fabric), page.fabricViewCopy(page.fabric));
  assert.equal(page.slotByNumber(3), page.slotByNumber(3));
  assert.equal(page.slotByNumber(3).serial, "SANITIZED-0003");
  const nextFabric = { ...buildFabric(8), nodes: buildFabric(8).nodes.slice(0, 3) };
  page.applyFabric(nextFabric, page.state.snapshot);
  assert.notEqual(page.nodeMap(nextFabric), page.nodeMap(page.fabric));
  assert.equal(page.nodeMap(nextFabric).size, 3);
});

test("kind labels come from a table and dead label branches are gone", () => {
  const page = loadFabricPage();
  assert.equal(page.formatKind("mpr-enclosure"), "MPR Enclosure");
  assert.equal(page.formatKind("ses-bay"), "SES Bay");
  assert.equal(page.formatKind("path-storage-enclosure"), "Path Storage Enclosure");
  assert.equal(page.formatKind("sas-widget"), "SAS Widget");
  assert.equal(page.formatKind(""), "Item");
  assert.match(FABRIC_SOURCE, /const KIND_LABELS = \{/);
  assert.doesNotMatch(functionSource("diskPathLabels"), /"Host" : storageFabric \? "Host"/);
  assert.doesNotMatch(functionSource("traceKindRank"), /backplane|storage-enclosure|mpr-enclosure/);
});

// Request-order tests run the complete asset and its registered DOM callbacks.
// Only transport and DOM primitives are synthetic; no handler is extracted.
const drainFabricTasks = () => new Promise((resolve) => setImmediate(resolve));

function clickFabricMarkup(page, attribute, value) {
  const markup = [...page.elements.values()].map((element) => element.innerHTML).join("\n");
  assert.ok(markup.includes(value === "" ? attribute : `${attribute}="${value}"`), `rendered ${attribute}=${value}`);
  const key = attribute.slice(5).replace(/-([a-z])/g, (_, letter) => letter.toUpperCase());
  const target = new page.Element();
  Object.assign(target, activationTarget(attribute, { [key]: value }, { scrollIntoView() {} }));
  page.handlers.get("click")({ target });
}

function aliasForm(page, label = "First draft") {
  const markup = page.elements.get("fabric-inspector-body").innerHTML;
  const tag = markup.match(/<input\b[^>]*data-fabric-alias-input[^>]*>/)?.[0];
  assert.ok(tag, "the real renderer opened an alias input");
  const input = new page.HTMLInputElement();
  input.dataset = Object.fromEntries([...tag.matchAll(/data-([\w-]+)="([^"]*)"/g)]
    .map(([, name, value]) => [name.replace(/-([a-z])/g, (_, letter) => letter.toUpperCase()), value]));
  input.value = label;
  input.matches = (selector) => selector === "[data-fabric-alias-input]";
  page.handlers.get("input")({ target: input });
  const form = new page.HTMLFormElement();
  form.querySelector = () => input;
  form.matches = (selector) => selector === "[data-fabric-alias-form]";
  form.classList = { add() {}, remove() {} };
  return { form, input };
}

function openFabricAlias(page, objectId = "expander:0:1", label) {
  if (page.state.aliasEditObjectId) clickFabricMarkup(page, "data-fabric-alias-cancel", "");
  clickFabricMarkup(page, "data-fabric-node", objectId);
  clickFabricMarkup(page, "data-fabric-alias-edit", objectId);
  return aliasForm(page, label);
}

function submitFabricAlias(page, form, clear = false) {
  if (clear) {
    const target = new page.Element();
    Object.assign(target, activationTarget("data-fabric-alias-clear", {}, { closest: () => form }));
    page.handlers.get("click")({ target });
  } else {
    page.handlers.get("submit")({ target: form, preventDefault() {} });
  }
}

function navigateFabric(page, kind, value) {
  const select = page.elements.get(`fabric-${kind}-select`);
  select.value = value;
  select.eventHandlers.get("change")();
}

function fabricResponse(system = "demo", enclosure = "enc-1", label = "Fresh graph") {
  const fabric = buildFabric();
  fabric.system_id = system;
  fabric.selected_enclosure_id = enclosure;
  fabric.nodes.find((node) => node.id === "expander:0:1").label = label;
  return fabric;
}

function resolveFabricRefresh(page, fabric, { graph = fabric, error = null } = {}) {
  const requests = page.requests.filter((request) => request.url.includes("force=false") && !request.settled);
  assert.equal(requests.length, 2, "one complete refresh is pending");
  for (const request of requests) {
    request.settled = true;
    if (request.url.includes("/api/sas-fabric")) {
      if (error) request.reject(new Error(error));
      else request.resolve(graph);
      continue;
    }
    request.resolve({
      selected_system_id: fabric.system_id, selected_enclosure_id: fabric.selected_enclosure_id,
      systems: [{ id: "demo", label: "First System" }, { id: "second", label: "Second System" }],
      enclosures: fabric.selected_enclosure_id == null ? [] : [
        { id: "enc-1", label: "First Shelf" }, { id: "enc-2", label: "Second Shelf" },
      ],
      slots: fabric.snapshot.slots,
      ...(fabric.snapshot.write_policy ? { write_policy: fabric.snapshot.write_policy } : {}),
    });
  }
}

for (const kind of ["enclosure", "system"]) {
  test(`alias ownership: retained ${kind} graph cannot reopen or submit while loading or after failure`, async () => {
    const page = loadFabricPage({ controlled: true });
    const { form } = openFabricAlias(page);
    navigateFabric(page, kind, kind === "system" ? "second" : "enc-2");
    assert.equal(page.state.aliasEditObjectId, null, "switch already clears the old editor");
    if (kind === "system") assert.doesNotMatch(page.requests.at(-1).url, /enclosure_id=/);
    // Reenter through the old graph card, not an editor supposedly kept open.
    clickFabricMarkup(page, "data-fabric-node", "expander:0:1");
    const target = new page.Element();
    Object.assign(target, activationTarget("data-fabric-alias-edit", { fabricAliasEdit: "expander:0:1" }));
    page.handlers.get("click")({ target });
    assert.equal(page.state.aliasEditObjectId, null, "retained graph cannot reopen an alias editor");
    submitFabricAlias(page, form);
    submitFabricAlias(page, form, true);
    assert.equal(page.requests.filter((request) => request.options.method === "POST").length, 0);
    page.requests.filter((request) => request.url.includes("force=false")).forEach((request) => {
      request.settled = true;
      request.reject(new Error("Synthetic refresh failure"));
    });
    await drainFabricTasks();
    page.handlers.get("click")({ target });
    submitFabricAlias(page, form);
    assert.equal(page.state.aliasEditObjectId, null, "failed refresh does not restore old graph authority");
    assert.equal(page.requests.filter((request) => request.options.method === "POST").length, 0);
    assert.match(page.state.error, /Synthetic refresh failure/);
    navigateFabric(page, kind, kind === "system" ? "second" : "enc-2");
    resolveFabricRefresh(page, fabricResponse(kind === "system" ? "second" : "demo", "enc-2"));
    await drainFabricTasks();
    const fresh = openFabricAlias(page, "expander:0:1", "New scope label");
    submitFabricAlias(page, fresh.form);
    const post = page.requests.find((request) => request.options.method === "POST");
    assert.ok(post, "successful refresh reactivates the complete editor-to-POST path");
    assert.equal(new URL(post.url, "https://synthetic.invalid").searchParams.get("enclosure_id"), "enc-2");
    post.resolve({ ok: true });
    await drainFabricTasks();
    const readback = page.requests.at(-1);
    readback.resolve(fabricResponse(kind === "system" ? "second" : "demo", "enc-2", "New scope label"));
    await drainFabricTasks();
    assert.equal(page.state.aliasEditObjectId, null);
    assert.match(page.elements.get("fabric-inspector-body").innerHTML, /New scope label/);
  });

  for (const phase of ["POST", "readback"]) {
    test(`alias ownership: late ${phase} cannot replace a newer ${kind} graph or draft`, async () => {
      const page = loadFabricPage({ controlled: true });
      const original = openFabricAlias(page);
      submitFabricAlias(page, original.form);
      const post = page.requests.find((request) => request.options.method === "POST");
      assert.match(post.url, /system_id=demo&enclosure_id=enc-1/);
      let delayed = post;
      if (phase === "readback") {
        post.resolve({ ok: true });
        await drainFabricTasks();
        delayed = page.requests.at(-1);
        assert.equal(delayed.url, "/api/sas-fabric?system_id=demo&enclosure_id=enc-1");
      }
      navigateFabric(page, kind, kind === "system" ? "second" : "enc-2");
      resolveFabricRefresh(page, fabricResponse(kind === "system" ? "second" : "demo", "enc-2", "New graph"));
      await drainFabricTasks();
      openFabricAlias(page, "expander:0:1", "Newer draft");
      const requestCount = page.requests.length;
      delayed.resolve(phase === "POST" ? { ok: true } : fabricResponse("demo", "enc-1", "Stale graph"));
      await drainFabricTasks();
      assert.equal(page.requests.length, requestCount, "stale POST cannot launch a readback in the new scope");
      assert.equal(page.state.fabric.selected_enclosure_id, "enc-2");
      assert.equal(page.state.fabric.nodes.find((node) => node.id === "expander:0:1").label, "New graph");
      assert.equal(page.state.aliasEditObjectId, "expander:0:1");
      assert.equal(page.state.aliasDraft, "Newer draft");
    });
  }
}

for (const phase of ["POST", "readback"]) {
  for (const successor of ["input", "reopen", "refresh", "roundtrip"]) {
    test(`alias ownership: ${phase} completion preserves same-view ${successor} ownership`, async () => {
      const page = loadFabricPage({ controlled: true });
      const original = openFabricAlias(page);
      submitFabricAlias(page, original.form);
      const post = page.requests.find((request) => request.options.method === "POST");
      let delayed = post;
      if (phase === "readback") {
        post.resolve({ ok: true });
        await drainFabricTasks();
        delayed = page.requests.at(-1);
      }
      if (successor === "refresh" || successor === "roundtrip") {
        if (successor === "roundtrip") {
          navigateFabric(page, "enclosure", "enc-2");
          resolveFabricRefresh(page, fabricResponse("demo", "enc-2"));
          await drainFabricTasks();
          navigateFabric(page, "enclosure", "enc-1");
        } else {
          page.elements.get("fabric-refresh-button").eventHandlers.get("click")();
        }
        resolveFabricRefresh(page, fabricResponse("demo", "enc-1", "Newest graph"));
        await drainFabricTasks();
      }
      if (successor === "input") {
        // Some predecessors close on POST rather than readback. Reopen only if needed.
        if (!page.state.aliasEditObjectId) openFabricAlias(page);
        aliasForm(page, "Newer draft");
      } else {
        openFabricAlias(page, "expander:0:1", "Newer draft");
      }
      const graph = page.state.fabric;
      const count = page.requests.length;
      delayed.resolve(phase === "POST" ? { ok: true } : fabricResponse("demo", "enc-1", "Stale graph"));
      await drainFabricTasks();
      assert.equal(page.state.aliasDraft, "Newer draft", "completion cannot clear a newer draft");
      assert.equal(page.state.aliasEditObjectId, "expander:0:1");
      assert.ok(page.state.fabric === graph, "stale readback cannot replace even a same-scope graph");
      assert.equal(page.requests.length, count);
    });
  }
}

for (const clear of [false, true]) {
  test(`alias ownership: current ${clear ? "clear" : "save"} captures scope and updates through readback`, async () => {
    const page = loadFabricPage({ controlled: true });
    const { form } = openFabricAlias(page, "expander:0:1", " Current label ");
    submitFabricAlias(page, form, clear);
    const post = page.requests.find((request) => request.options.method === "POST");
    assert.equal(JSON.parse(post.options.body).label, clear ? "" : "Current label");
    assert.equal(JSON.parse(post.options.body).object_id, "expander:0:1");
    post.resolve({ ok: true });
    await drainFabricTasks();
    assert.equal(page.requests.at(-1).url, "/api/sas-fabric?system_id=demo&enclosure_id=enc-1");
    page.requests.at(-1).resolve(fabricResponse("demo", "enc-1", clear ? "Original label" : "Current label"));
    await drainFabricTasks();
    assert.equal(page.state.aliasEditObjectId, null);
    assert.match(page.elements.get("fabric-inspector-body").innerHTML, clear ? /Original label/ : /Current label/);
  });
}

for (const phase of ["POST", "readback"]) {
  test(`alias ownership: same-scope refresh alone fences ${phase} without a newer editor`, async () => {
    const page = loadFabricPage({ controlled: true });
    const { form } = openFabricAlias(page);
    submitFabricAlias(page, form);
    let delayed = page.requests.find((request) => request.options.method === "POST");
    if (phase === "readback") {
      delayed.resolve({ ok: true });
      await drainFabricTasks();
      delayed = page.requests.at(-1);
    }
    page.elements.get("fabric-refresh-button").eventHandlers.get("click")();
    resolveFabricRefresh(page, fabricResponse("demo", "enc-1", "Latest refresh"));
    await drainFabricTasks();
    const count = page.requests.length;
    delayed.resolve(phase === "POST" ? { ok: true } : fabricResponse("demo", "enc-1", "Stale readback"));
    await drainFabricTasks();
    assert.equal(page.requests.length, count, "refresh generation retires the prior alias operation");
    assert.equal(page.state.fabric.nodes.find((node) => node.id === "expander:0:1").label, "Latest refresh");
    assert.equal(page.state.aliasDraft, "First draft");
  });
}

for (const status of [401, 403, 500]) {
  for (const stale of [false, true]) {
    test(`alias ownership: ${stale ? "stale" : "current"} POST ${status} preserves error ownership`, async () => {
      const page = loadFabricPage({ controlled: true });
      const { form } = openFabricAlias(page);
      submitFabricAlias(page, form);
      const post = page.requests.find((request) => request.options.method === "POST");
      if (stale) openFabricAlias(page, "expander:0:1", "Newer draft");
      post.resolve({ detail: "Synthetic write refusal" }, status);
      await drainFabricTasks();
      assert.equal(page.state.aliasDraft, stale ? "Newer draft" : "First draft");
      assert.equal(page.state.writePolicy.enabled, stale || status !== 401);
      assert.equal(page.state.error, stale ? null : "Synthetic write refusal");
      assert.equal(page.requests.filter((request) => request.url.startsWith("/api/sas-fabric?")).length, 0);
    });
  }
}

test("alias ownership: failed same-scope refresh stays inert and mismatched successful payload does not grant writes", async () => {
  const page = loadFabricPage({ controlled: true });
  const { form } = openFabricAlias(page);
  page.elements.get("fabric-refresh-button").eventHandlers.get("click")();
  page.requests.filter((request) => request.url.includes("force=false")).forEach((request) => {
    request.settled = true;
    request.reject(new Error("Synthetic refresh failure"));
  });
  await drainFabricTasks();
  submitFabricAlias(page, form);
  assert.equal(page.requests.filter((request) => request.options.method === "POST").length, 0);
  assert.equal(page.elements.get("fabric-map-panel").inert, true);
  const smartCountBeforeMismatch = page.requests.filter((request) => request.url.includes("/smart")).length;
  navigateFabric(page, "enclosure", "enc-2");
  resolveFabricRefresh(page, fabricResponse("demo", "enc-2"), { graph: fabricResponse() });
  await drainFabricTasks();
  assert.equal(page.elements.get("fabric-map-panel").inert, true, "displayed and selected enclosure must agree");
  assert.equal(page.requests.filter((request) => request.url.includes("/smart")).length, smartCountBeforeMismatch, "mismatched scope must not request SMART");
  submitFabricAlias(page, form);
  assert.equal(page.requests.filter((request) => request.options.method === "POST").length, 0);
});

function diskPage(bay, options = {}) {
  const page = loadFabricPage({ controlled: true, ...options });
  page.state.snapshot.systems.push({ id: "second", label: "Second System" });
  page.state.snapshot.enclosures.push({ id: "enc-2", label: "Second Shelf" });
  page.state.snapshot.slots[bay].health = "ONLINE";
  page.state.mode = "disk";
  page.state.selectedTraceId = `bay:${bay}`;
  page.render();
  return page;
}

function diskPanels(page) {
  return ["fabric-map-panel", "fabric-inspector-body"].map((id) => page.elements.get(id).innerHTML);
}

test("Storage Fabric accepts an explicit no-shelf system but not a missing shelf field", async () => {
  const page = diskPage(0);
  const next = fabricResponse("second", null);
  next.available = false;
  next.snapshot.slots = [];
  navigateFabric(page, "system", "second");
  resolveFabricRefresh(page, next);
  await drainFabricTasks();
  assert.equal(page.elements.get("fabric-system-select").value, "second");
  assert.match(page.elements.get("fabric-api-chip").textContent, /OFF$/);
  assert.equal(page.replaceStateLog.at(-1), "/sas-fabric?system_id=second&mode=disk");

  const refresh = page.refreshFabric();
  assert.match(page.elements.get("fabric-status-text").textContent, /Still showing Second System\.$/);
  const missing = { ...next };
  delete missing.selected_enclosure_id;
  resolveFabricRefresh(page, missing);
  await refresh;
  assert.match(page.elements.get("fabric-api-chip").textContent, /ERR$/);
});

test("a failed shelf switch keeps the pending SMART reading for the bay still shown", async () => {
  const page = diskPage(0);
  const smart = page.requests.find((request) => request.url.includes("/slots/0/smart"));
  navigateFabric(page, "enclosure", "enc-2");
  smart.resolve({ available: true, smart_health_status: "FAILED", temperature_c: 61 });
  await drainFabricTasks();
  resolveFabricRefresh(page, fabricResponse("demo", "enc-2"), { error: "Synthetic map failure" });
  await drainFabricTasks();
  for (const html of diskPanels(page)) {
    assert.match(html, /SANITIZED-0000/);
    assert.match(html, /FAILED \/ 61 C/);
  }
});

test("Disk Path never replaces FAILED with inventory ONLINE on an unsuccessful refresh", async () => {
  const page = diskPage(0);
  const smart = page.requests.find((request) => request.url.includes("/slots/0/smart"));
  smart.resolve({ available: true, smart_health_status: "FAILED", temperature_c: 61 });
  await drainFabricTasks();
  const checkHealth = () => {
    const [map, inspector] = diskPanels(page);
    assert.match(map, /FAILED \/ 61 C/);
    assert.match(inspector, /FAILED/);
  };
  checkHealth();
  const refresh = page.refreshFabric();
  page.signOutFabricReadUi();
  checkHealth();
  resolveFabricRefresh(page, fabricResponse(), { error: "Synthetic map failure" });
  await refresh;
  checkHealth();
});

test("a pending FAILED reading survives same-disk refreshes and a late map failure", async () => {
  const page = diskPage(0);
  for (const error of [null, null, "Synthetic map failure"]) {
    const refresh = page.refreshFabric();
    resolveFabricRefresh(page, fabricResponse(), { error });
    await refresh;
  }
  const reads = page.requests.filter((request) => request.url.includes("/slots/0/smart"));
  assert.equal(reads.length, 1);
  reads[0].resolve({ available: true, smart_health_status: "FAILED", temperature_c: 61 });
  await drainFabricTasks();
  for (const html of diskPanels(page)) assert.match(html, /FAILED/);
});

for (const kind of ["enclosure", "system"]) {
  test(`Disk Path rejects ${kind} replies that disagree with each other or the request`, async () => {
    const page = diskPage(0);
    const inventory = fabricResponse("demo", kind === "system" ? "enc-1" : "enc-2");
    inventory.snapshot.slots[0].serial = "SANITIZED-NEW";
    navigateFabric(page, kind, kind === "system" ? "second" : "enc-2");
    resolveFabricRefresh(page, inventory, { graph: fabricResponse() });
    await drainFabricTasks();
    assert.match(page.elements.get("fabric-api-chip").textContent, /ERR$/);
    assert.equal(page.elements.get("fabric-map-panel").inert, true);
    for (const html of diskPanels(page)) {
      assert.match(html, /SANITIZED-0000/);
      assert.doesNotMatch(html, /SANITIZED-NEW/);
    }
  });

  test(`failed ${kind} switch keeps the selected bay, SMART, links and load error together`, async () => {
    const backLink = {};
    const page = diskPage(3, { backLink, writePolicy: { enabled: true, mode: "basic" } });
    const late = page.requests.find((request) => request.url.includes("/slots/0/smart"));
    const oldSmart = page.requests.find((request) => request.url.includes("/slots/3/smart"));
    oldSmart.resolve({ available: true, smart_health_status: "FAILED", temperature_c: 61 });
    await drainFabricTasks();
    const nextSystem = kind === "system" ? "second" : "demo";
    const target = kind === "system" ? nextSystem : "enc-2";
    const next = fabricResponse(nextSystem, "enc-2");
    next.snapshot.slots[0].serial = "SANITIZED-NEXT";
    const checkDisplayed = () => {
      assert.equal(page.elements.get("fabric-system-select").value, "demo");
      assert.equal(page.elements.get("fabric-enclosure-select").value, "enc-1");
      assert.equal(page.replaceStateLog.at(-1), "/sas-fabric?system_id=demo&enclosure_id=enc-1&mode=disk");
      assert.equal(backLink.href, "/?system_id=demo&enclosure_id=enc-1");
      for (const html of diskPanels(page)) {
        assert.match(html, /SANITIZED-0003/);
        assert.match(html, /FAILED/);
      }
    };
    navigateFabric(page, kind, target);
    checkDisplayed();
    assert.match(page.elements.get("fabric-status-text").textContent, /nas\.example\.test \/ Demo JBOD/);
    resolveFabricRefresh(page, next, { error: "Synthetic map failure" });
    await drainFabricTasks();
    checkDisplayed();
    assert.equal(page.requests.some((request) => request.url.includes("/smart") && request.url.includes(target)), false);
    page.signOutFabricReadUi();
    assert.match(page.elements.get("fabric-status-text").textContent, /Synthetic map failure/);
    assert.equal(page.elements.get("fabric-map-panel").inert, true);

    for (const status of [401, 200]) {
      page.elements.get("fabric-read-ui-auth-username").value = "operator";
      page.elements.get("fabric-read-ui-auth-password").value = "synthetic";
      const auth = page.submitFabricReadUiSignIn({ preventDefault() {} });
      page.requests.at(-1).resolve({ ok: status === 200 }, status);
      await auth;
      assert.equal(page.state.writePolicy.enabled, status === 200);
      assert.match(page.elements.get("fabric-status-text").textContent, /Synthetic map failure/);
      assert.equal(page.elements.get("fabric-map-panel").inert, true);
    }
    navigateFabric(page, kind, target);
    resolveFabricRefresh(page, next);
    await drainFabricTasks();
    const query = `system_id=${nextSystem}&enclosure_id=enc-2`;
    assert.equal(page.replaceStateLog.at(-1), `/sas-fabric?${query}&mode=disk`);
    assert.equal(backLink.href, `/?${query}`);
    assert.equal(page.elements.get("fabric-system-select").title, nextSystem === "second" ? "Second System" : "First System");
    assert.equal(page.elements.get("fabric-enclosure-select").title, "Second Shelf");
    assert.equal(page.elements.get("fabric-map-panel").inert, false);
    const fresh = page.requests.find((request) => request.url.includes(`/slots/0/smart?${query}`));
    late.resolve({ available: true, smart_health_status: "LATE-OLD-SMART" });
    await drainFabricTasks();
    for (const html of diskPanels(page)) assert.doesNotMatch(html, /LATE-OLD-SMART/);
    fresh.resolve({ available: true, smart_health_status: "PASSED", temperature_c: 33 });
    await drainFabricTasks();
    for (const html of diskPanels(page)) {
      assert.match(html, /SANITIZED-NEXT/);
      assert.match(html, /PASSED/);
      assert.doesNotMatch(html, /FAILED|LATE-OLD-SMART/);
    }
  });
}

// The Recent event sample's scroll region is keyboard-focusable (a narrow screen
// scrolls the wide table without a mouse). A pending SMART read that completes
// re-renders the map with innerHTML, so the region needs a per-table identity
// in the focus memory, and its scroll offset must survive the rebuild.
function pageWithOpenEventSample() {
  const page = loadFabricPage();
  const controller = page.fabric.nodes.find((node) => node.id === "controller:mpr1");
  controller.metrics.kernel_diagnostics = {
    event_count: 3,
    devices: ["da3"],
    recent_events: [
      { device: "da3", message: "synthetic error", severity: "error" },
      { device: "da3", message: "synthetic warning", severity: "warning" },
      { device: "da3", message: "synthetic info", severity: "info" },
    ],
  };
  page.state.mode = "disk";
  page.state.selectedTraceId = "bay:3";
  page.state.selectedDiskTraceId = "bay:3";
  page.render();
  for (const key of Object.keys(page.state.diagnosticTables)) {
    page.state.diagnosticTables[key].open = true;
    page.state.openEvidencePanels.add(key);
  }
  page.render();
  return page;
}

function eventSampleRegionTag(page) {
  const html = page.elements.get("fabric-map-panel").innerHTML;
  const tag = html.match(/<div\b[^>]*class="fabric-diagnostic-table-wrap"[^>]*>/)?.[0];
  assert.ok(tag, "the renderer emits the event sample's scroll region");
  assert.match(tag, /tabindex="0"/, "the region is keyboard-focusable");
  return tag;
}

function focusMapTag(page, tag) {
  const attrs = new Map(Array.from(tag.matchAll(/([\w-]+)="([^"]*)"/g)).map((match) => [match[1], match[2]]));
  const panel = page.elements.get("fabric-map-panel");
  page.document.activeElement = {
    getAttribute: (name) => (attrs.has(name) ? attrs.get(name) : null),
    hasAttribute: (name) => attrs.has(name),
    closest: (selector) => (selector.includes("#fabric-map-panel") ? panel : null),
  };
  return panel;
}

async function completePendingSmartRead(page, panel) {
  const writes = panel.innerHTMLWrites;
  const renders = page.counters.renders;
  assert.equal(page.fetchLog.filter((url) => url.includes("/api/slots/3/smart")).length, 1, "one SMART read is pending");
  await page.resolvePending();
  assert.ok(page.counters.renders > renders, "the SMART result re-renders the page");
  assert.ok(panel.innerHTMLWrites > writes, "the map holding the sample region is rebuilt");
}

test("control: the sample's filter box regains focus when a pending SMART read re-renders the map", async () => {
  const page = pageWithOpenEventSample();
  const html = page.elements.get("fabric-map-panel").innerHTML;
  const tag = html.match(/<input\b[^>]*data-fabric-diagnostic-filter-key="[^"]*"[^>]*>/)?.[0];
  assert.ok(tag);
  const panel = focusMapTag(page, tag);
  await completePendingSmartRead(page, panel);
  assert.equal(page.focusLog.filter((entry) => entry.startsWith("<")).length, 1);
  assert.match(page.focusLog[0], /data-fabric-diagnostic-filter-key/);
});

test("the event sample's scroll region keeps keyboard focus when a pending SMART read re-renders the map", async () => {
  const page = pageWithOpenEventSample();
  const tag = eventSampleRegionTag(page);
  const tableKey = page.elements.get("fabric-map-panel").innerHTML.match(/data-fabric-diagnostic-table-key="([^"]+)"/)?.[1];
  assert.ok(tableKey);
  const panel = focusMapTag(page, tag);
  await completePendingSmartRead(page, panel);
  assert.equal(page.focusLog.length, 1, "the focused sample region must be re-focused after the rebuild");
  assert.match(page.focusLog[0], /class="fabric-diagnostic-table-wrap"/);
  assert.ok(page.focusLog[0].includes(`="${tableKey}"`), "the region is found by its own table's identity");
});

test("the event sample's scroll region keeps its scroll offset when a pending SMART read re-renders the map", async () => {
  const page = pageWithOpenEventSample();
  const panel = page.elements.get("fabric-map-panel");
  const [region] = panel.querySelectorAll("[data-fabric-diagnostic-scroll-key]");
  assert.ok(region, "the sample region carries a per-table scroll identity");
  region.scrollLeft = 240;
  region.scrollTop = 12;
  focusMapTag(page, eventSampleRegionTag(page));
  await completePendingSmartRead(page, panel);
  const [rebuilt] = panel.querySelectorAll("[data-fabric-diagnostic-scroll-key]");
  assert.equal(rebuilt.scrollLeft, 240, "horizontal offset survives the rebuild");
  assert.equal(rebuilt.scrollTop, 12, "vertical offset survives the rebuild");
});

test("an unfocused event sample keeps its horizontal offset across a re-render", () => {
  const page = pageWithOpenEventSample();
  const panel = page.elements.get("fabric-map-panel");
  const [region] = panel.querySelectorAll("[data-fabric-diagnostic-scroll-key]");
  assert.ok(region, "the sample region carries a per-table scroll identity");
  region.scrollLeft = 180;
  page.document.activeElement = null;
  const writes = panel.innerHTMLWrites;
  page.render();
  assert.ok(panel.innerHTMLWrites > writes);
  const [rebuilt] = panel.querySelectorAll("[data-fabric-diagnostic-scroll-key]");
  assert.equal(rebuilt.scrollLeft, 180);
  assert.equal(page.focusLog.length, 0, "nothing is focused that was not focused before");
});

// #1950: Storage Fabric SMART failure/partial protection, rename lockout, and busy retry.
for (const [kind, settleBad] of [
  ["timeout", (req) => req.reject(new DOMException("signal timed out", "TimeoutError"))],
  ["503 busy", (req) => req.resolve({ detail: "The inventory is still refreshing. Try again in a moment." }, 503, { "Retry-After": "1" })],
  ["refused HTTP 403", (req) => req.resolve({ detail: "SMART access refused." }, 403)],
  ["refused JSON available:false", (req) => req.resolve({ available: false, message: "SMART refused by host." })],
  ["partial unread health", (req) => req.resolve({ available: true, smart_health_status: null, temperature_c: 40, unread_fields: ["smart_health_status"] })],
  ["partial missing health", (req) => req.resolve({ available: true, smart_health_status: null, temperature_c: 40 })],
]) {
  test(`SMART ${kind} never replaces known FAILED with ONLINE or empty on page, Disk Path, Topology, or SMART table`, async () => {
    const page = diskPage(0);
    const first = page.requests.find((request) => request.url.includes("/slots/0/smart"));
    first.resolve({ available: true, smart_health_status: "FAILED", smart_health_words: "Pre-Fail", temperature_c: 61 });
    await drainFabricTasks();

    const [key] = Object.keys(page.state.smartSummaries);
    assert.ok(key);
    page.state.smartSummaries[key].requestedAt = 1;
    page.state.smartSummaries[key].readAt = Date.parse("2026-11-11T12:00:00Z");
    const smartBefore = page.requests.length;
    page.render();
    let handled = 0;
    while (handled < 5) {
      const pending = page.requests.slice(smartBefore + handled).filter((r) => r.url.includes("/slots/0/smart"));
      if (!pending.length) break;
      for (const req of pending) {
        handled += 1;
        settleBad(req);
      }
      await drainFabricTasks();
      if (kind === "503 busy" && handled < 4) {
        page.flushTimers();
        await drainFabricTasks();
      } else {
        break;
      }
    }
    if (kind === "503 busy") assert.equal(handled, 4, "busy SMART retries 3 times after initial attempt");
    else assert.equal(handled, 1);

    const [diskHtml, inspectorHtml] = diskPanels(page);
    page.state.mode = "topology";
    page.renderInspector(page.state.fabric, true);
    const topoHtml = page.elements.get("fabric-inspector-body").innerHTML;

    for (const [label, html] of [["Disk Path", diskHtml], ["Inspector", inspectorHtml], ["Topology", topoHtml]]) {
      assert.match(html, /FAILED \(Pre-Fail\)/, `${label} keeps FAILED (Pre-Fail) after ${kind}`);
      assert.doesNotMatch(html, /fabric-selected-bay-state">ONLINE/, `${label} hero never falls back to ONLINE`);
      assert.doesNotMatch(html, /<em>Health<\/em>ONLINE/, `${label} Health never falls back to ONLINE`);
      assert.match(html, /older reading|showing the reading from|Showing the reading from/, `${label} notes the reading is older`);
    }
    if (kind === "timeout") {
      assert.match(inspectorHtml, /id="fabric-smart-retry-button"/, "timeout offers Retry SMART button");
      const beforeRetry = page.requests.length;
      page.handleFabricActivation({ closest: (sel) => (sel === "#fabric-smart-retry-button" ? {} : null) });
      const retryReq = page.requests.slice(beforeRetry).find((r) => r.url.includes("/slots/0/smart"));
      assert.ok(retryReq, "clicking Retry SMART dispatches a fresh read");
      retryReq.resolve({ available: true, smart_health_status: "PASSED", temperature_c: 34 });
      await drainFabricTasks();
    } else {
      page.state.smartSummaries[key].requestedAt = 1;
      delete page.state.smartSummaries[key].retryNotBefore;
      const beforeClear = page.requests.length;
      page.render();
      const clearReq = page.requests.slice(beforeClear).find((r) => r.url.includes("/slots/0/smart"));
      assert.ok(clearReq);
      clearReq.resolve({ available: true, smart_health_status: "PASSED", temperature_c: 34 });
      await drainFabricTasks();
    }
    page.state.mode = "disk";
    page.render();
    const [clearedDisk, clearedInspector] = diskPanels(page);
    assert.match(clearedDisk, /<em>Health<\/em>PASSED \/ 34 C/);
    assert.match(clearedInspector, /fabric-selected-bay-state">ONLINE/);
    assert.doesNotMatch(clearedInspector, /Showing the reading from|showing the reading from/);
  });
}

test("Storage Fabric 403 rename refusal leaves controls usable and refresh syncs write_policy", async () => {
  const page = loadFabricPage({
    controlled: true,
    writePolicy: { enabled: true, mode: "network", public_origin: "https://jbod.example.test" },
  });
  const { form } = openFabricAlias(page);
  submitFabricAlias(page, form);
  const firstPost = page.requests.find((request) => request.options.method === "POST");
  firstPost.resolve({ detail: "Cross-origin Main UI mutation rejected." }, 403);
  await drainFabricTasks();
  assert.equal(page.state.writePolicy.enabled, true, "403 must not disable all renaming");
  assert.match(page.state.error, /Open the UI at https:\/\/jbod\.example\.test/);

  submitFabricAlias(page, form);
  const posts = page.requests.filter((request) => request.options.method === "POST");
  assert.equal(posts.length, 2, "second rename is still allowed after a 403");

  const next = fabricResponse();
  next.snapshot.write_policy = { enabled: false, mode: "read_only", reason: "Read-only display." };
  const refresh = page.refreshFabric(false);
  resolveFabricRefresh(page, next);
  await refresh;
  assert.equal(page.state.writePolicy.mode, "read_only");
  assert.equal(page.state.writePolicy.enabled, false);
  assert.equal(page.document.body.classList.classes.has("read-only-display"), true);
});

test("refreshFabric retries busy 503 with Retry-After on cached reads, never on forced reads", async () => {
  const page = loadFabricPage({ controlled: true });
  const refresh = page.refreshFabric(false);
  const initialInv = page.requests.filter((r) => r.url.includes("/api/inventory"));
  const initialFab = page.requests.filter((r) => r.url.includes("/api/sas-fabric"));
  initialInv.at(-1).resolve({ detail: "The inventory is still refreshing. Try again in a moment." }, 503, { "Retry-After": "1" });
  initialFab.at(-1).resolve({ detail: "The inventory is still refreshing. Try again in a moment." }, 503, { "Retry-After": "1" });
  await drainFabricTasks();
  assert.match(page.elements.get("fabric-status-text").textContent, /Trying again in 1 s \(retry 1 of 3\)/);
  page.flushTimers();
  await drainFabricTasks();
  const retryInv = page.requests.filter((r) => r.url.includes("/api/inventory"));
  const retryFab = page.requests.filter((r) => r.url.includes("/api/sas-fabric"));
  assert.equal(retryInv.length, initialInv.length + 1);
  assert.equal(retryFab.length, initialFab.length + 1);
  const ok = fabricResponse();
  retryInv.at(-1).resolve({
    selected_system_id: ok.system_id, selected_enclosure_id: ok.selected_enclosure_id,
    systems: [{ id: "demo", label: "First System" }], enclosures: [{ id: "enc-1", label: "First Shelf" }],
    slots: ok.snapshot.slots,
  });
  retryFab.at(-1).resolve(ok);
  await refresh;
  assert.equal(page.state.loadError, null);
  assert.equal(page.state.fabricScopeReady, true);
  assert.doesNotMatch(page.elements.get("fabric-api-chip").textContent, /ERR$/);

  const forcedCountBefore = page.requests.filter((r) => r.url.includes("/api/inventory")).length;
  const forced = page.refreshFabric(true);
  page.requests.filter((r) => r.url.includes("/api/inventory")).at(-1).resolve({ detail: "Still refreshing" }, 503, { "Retry-After": "1" });
  page.requests.filter((r) => r.url.includes("/api/sas-fabric")).at(-1).resolve({ detail: "Still refreshing" }, 503, { "Retry-After": "1" });
  await forced;
  assert.equal(page.requests.filter((r) => r.url.includes("/api/inventory")).length, forcedCountBefore + 1);
  assert.match(page.elements.get("fabric-api-chip").textContent, /ERR$/);
});

test("two-NVMe Linux example shows the same words and colours on main page and Storage Fabric across all SMART transitions (#1950, #1960)", async () => {
  const uiShared = require("../../app/static/ui_shared_helpers");
  const formatters = require("../../app/static/app_smart_formatters");
  const appSource = fs.readFileSync(path.join(ROOT, "app/static/app.js"), "utf8");
  const styleSource = fs.readFileSync(path.join(ROOT, "app/static/style.css"), "utf8");
  const extractApp = (name) => {
    const start = appSource.indexOf(`function ${name}(`);
    assert.notEqual(start, -1, `missing ${name}`);
    const bodyStart = appSource.indexOf("{", appSource.indexOf(")", start));
    let depth = 0;
    for (let i = bodyStart; i < appSource.length; i += 1) {
      if (appSource[i] === "{") depth += 1;
      else if (appSource[i] === "}") { depth -= 1; if (depth === 0) return appSource.slice(start, i + 1); }
    }
    throw new Error(`unterminated ${name}`);
  };
  const makeNvmeSlots = () => [0, 1].map((slot) => ({
    slot, slot_label: `0${slot}`, present: true, presence_known: true,
    state: "unknown", non_identify_state: "unknown", health: null,
    device_name: `nvme${slot}n1`, serial: `SANITIZED-NVME-00${slot}`,
    model: "Synthetic NVMe", smart_device_names: [`/dev/nvme${slot}n1`],
  }));

  // 1) Real main-page functions + tile + detail pill.
  const mainSlots = makeNvmeSlots();
  const tileClasses = new Set(["slot-tile", "state-unknown"]);
  const tileChildren = [];
  const mainTile = {
    classList: {
      toggle(name, force) { if (force) tileClasses.add(name); else tileClasses.delete(name); },
      contains: (name) => tileClasses.has(name),
    },
    querySelector: (sel) => tileChildren.find((c) => sel === `.${c.className}`) || null,
    appendChild: (node) => { tileChildren.push(node); return node; },
  };
  const mainBox = vm.createContext({
    document: { createElement: (tag) => ({ tag, className: "", textContent: "", remove() { const idx = tileChildren.indexOf(this); if (idx >= 0) tileChildren.splice(idx, 1); } }) },
    ...uiShared, ...formatters,
    SMART_SUMMARY_REQUEST_TIMEOUT_MS: uiShared.SMART_SUMMARY_REQUEST_TIMEOUT_MS,
    formatTimestamp: (v) => String(v),
    currentPlatform: () => "linux", persistentIdLabel: () => "LUN",
    appendHeatmapTooltipLines: (lines) => lines, formatSesHostValue: () => "n/a", formatSesStateValue: () => "n/a",
  });
  vm.runInContext(
    ["slotOccupancy", "stateLabel", "slotLocationLabel", "isPlaceholderHintLabel", "liveSlotSecondaryLabel", "formatSlotHealth", "buildTooltipLines", "applySmartFaultToTile"]
      .map(extractApp).join("\n")
      + "\nthis.api = { slotOccupancy, stateLabel, liveSlotSecondaryLabel, buildTooltipLines, applySmartFaultToTile };",
    mainBox,
  );
  const mainSnapshot = (slot, entry, nowMs = Date.parse("2026-11-11T12:20:00Z")) => {
    const display = uiShared.displaySlotState(slot, entry, mainBox.api.slotOccupancy(slot), { fallbackLabel: mainBox.api.stateLabel(slot), now: nowMs });
    tileClasses.clear();
    tileClasses.add("slot-tile");
    tileClasses.add(`state-${display.visualState}`);
    mainBox.api.applySmartFaultToTile(mainTile, entry, slot);
    return {
      colour: display.base === "unknown" ? "blue" : display.base === "healthy" ? "green" : display.base === "fault" ? "red" : display.base,
      label: display.label,
      tileSecondary: mainBox.api.liveSlotSecondaryLabel(slot, null, entry),
      smartText: formatters.formatSmartHealthStatusValue(entry),
      keptNote: entry?.keptAfter ? uiShared.smartKeptReadingNote(entry, (v) => String(v)) : null,
      timedOut: Boolean(entry?.timedOut),
      faultBadge: tileClasses.has("smart-failed"),
    };
  };

  // 2) Real Storage Fabric page (full sas_fabric_view.js + ui_shared_helpers.js).
  const fabricSlots = makeNvmeSlots();
  const linuxFabric = {
    available: true, platform: "linux", system_id: "linux-nvme", system_label: "linux.example.test",
    selected_enclosure_id: "enc-nvme",
    nodes: [
      { id: "host", kind: "host", label: "linux.example.test", status: "online", metrics: {}, related_slots: [0, 1], raw: {} },
      ...fabricSlots.map((s) => ({ id: `bay:${s.slot}`, kind: "bay", label: `Bay ${s.slot_label}`, status: "unknown", related_slots: [s.slot], metrics: { device_name: s.device_name }, raw: {} })),
    ],
    traces: fabricSlots.map((s) => ({
      id: `bay:${s.slot}`, kind: "bay", label: `Bay ${s.slot_label}`, status: "unknown", slots: [s.slot],
      node_ids: ["host", `bay:${s.slot}`], link_ids: [],
      metrics: { device_name: s.device_name, serial: s.serial, model: s.model, path_states: [{ controller: "nvme", state: "unknown", device_name: s.device_name }] },
      evidence: [],
    })),
    links: [], controllers: [], paths: [], expanders: [], enclosures: [], warnings: [], sources: {}, raw: {},
    snapshot: {
      selected_system_id: "linux-nvme", selected_enclosure_id: "enc-nvme", platform: "linux",
      systems: [{ id: "linux-nvme", label: "linux.example.test" }],
      enclosures: [{ id: "enc-nvme", label: "NVMe Host" }],
      layout_rows: [[0, 1]], slots: fabricSlots,
    },
  };
  const page = loadFabricPage({ controlled: true, fabric: linuxFabric });
  page.state.mode = "disk";
  page.state.selectedTraceId = "bay:0";
  page.state.selectedDiskTraceId = "bay:0";
  page.render();
  const fabricView = () => {
    const [diskHtml, inspectorHtml] = diskPanels(page);
    const heroMatch = inspectorHtml.match(/fabric-selected-bay-hero status-([a-z0-9-]+)/);
    const stateMatch = inspectorHtml.match(/fabric-selected-bay-state">([^<]+)</);
    const cardMatch = diskHtml.match(/disk-path-card status-([a-z0-9-]+)[^>]*>[\s\S]*?<span class="disk-path-kind">Disk<\/span>/);
    const heroTone = heroMatch?.[1];
    const colour = heroTone === "unknown" ? "blue" : heroTone === "healthy" ? "green" : (heroTone === "failed" || heroTone === "fault") ? "red" : heroTone;
    return { colour, heroTone, cardTone: cardMatch?.[1], label: stateMatch?.[1], diskHtml, inspectorHtml };
  };

  // Verify CSS maps blue/green/red consistently on both pages.
  assert.match(styleSource, /\.slot-tile\.state-unknown::after[\s\S]*var\(--unknown\)/);
  assert.match(styleSource, /\.fabric-selected-bay-hero\.status-unknown\s*\{[\s\S]*var\(--unknown\)/);
  assert.match(styleSource, /\.disk-path-card\.status-unknown\s*\{[\s\S]*var\(--unknown\)/);

  // Step 1: Before SMART — both pages blue, "Health not reported".
  let mainEntry = null;
  let m = mainSnapshot(mainSlots[0], mainEntry);
  let f = fabricView();
  assert.equal(m.colour, "blue");
  assert.equal(f.colour, "blue");
  assert.equal(m.label, "Health not reported");
  assert.equal(f.label, "Health not reported");
  assert.equal(m.tileSecondary, "Not reported");
  assert.match(f.diskHtml, /<em>Health<\/em>Health not reported/);

  const settleBoth = async (replyOrError, nowMs) => {
    const owner = uiShared.startSmartSummaryRead(mainEntry);
    mainEntry = replyOrError instanceof Error
      ? uiShared.settleSmartSummaryEntry(owner, null, replyOrError, { now: nowMs })
      : uiShared.settleSmartSummaryEntry(owner, replyOrError, null, { now: nowMs });
    const req = page.requests.filter((r) => r.url.includes("/slots/0/smart")).at(-1);
    assert.ok(req, "expected SMART request on Storage Fabric");
    if (replyOrError instanceof Error) req.reject(replyOrError);
    else req.resolve(replyOrError);
    await drainFabricTasks();
    return [mainSnapshot(mainSlots[0], mainEntry), fabricView()];
  };
  const triggerFabricReread = () => {
    const [key] = Object.keys(page.state.smartSummaries);
    page.state.smartSummaries[key].requestedAt = 1;
    page.render();
  };

  // Step 2: After PASSED — both pages green, "SMART passed", SMART says "PASSED".
  [m, f] = await settleBoth({ available: true, smart_health_status: "PASSED", temperature_c: 35 }, Date.parse("2026-11-11T12:00:00Z"));
  assert.equal(m.colour, "green");
  assert.equal(f.colour, "green");
  assert.equal(m.label, "SMART passed");
  assert.equal(f.label, "SMART passed");
  assert.equal(m.smartText, "PASSED");
  assert.equal(m.faultBadge, false);
  assert.match(f.inspectorHtml, /<em>Health<\/em>PASSED/);
  assert.match(f.diskHtml, /<em>Health<\/em>PASSED \/ 35 C/);

  // Step 3: After timed-out re-read following PASSED — both pages revert to blue "Health not reported", keeping older PASSED + Retry SMART.
  triggerFabricReread();
  [m, f] = await settleBoth(new DOMException("signal timed out", "TimeoutError"), Date.parse("2026-11-11T12:06:00Z"));
  assert.equal(m.colour, "blue");
  assert.equal(f.colour, "blue");
  assert.equal(m.label, "Health not reported");
  assert.equal(f.label, "Health not reported");
  assert.equal(m.smartText, "PASSED");
  assert.equal(m.timedOut, true);
  assert.match(m.keptNote || "", /SMART did not answer within 15 s; showing the reading from/);
  assert.match(f.inspectorHtml, /<em>Health<\/em>PASSED/);
  assert.match(f.inspectorHtml, /SMART did not answer within 15 s; showing the reading from/);
  assert.match(f.inspectorHtml, /id="fabric-smart-retry-button"/);

  // Step 4: After FAILED — both pages red, "SMART failed", SMART says "FAILED!", main tile shows SMART FAIL badge.
  triggerFabricReread();
  [m, f] = await settleBoth({ available: true, smart_health_status: "FAILED", smart_health_words: "FAILED!", temperature_c: 62 }, Date.parse("2026-11-11T12:12:00Z"));
  assert.equal(m.colour, "red");
  assert.equal(f.colour, "red");
  assert.equal(m.label, "SMART failed");
  assert.equal(f.label, "SMART failed");
  assert.equal(m.smartText, "FAILED!");
  assert.equal(m.faultBadge, true);
  assert.equal(m.keptNote, null);
  assert.match(f.inspectorHtml, /<em>Health<\/em>FAILED!/);
  assert.doesNotMatch(f.inspectorHtml, /showing the reading from/i);

  // Step 5: After timed-out re-read following FAILED — both pages stay red "SMART failed", keeping older FAILED! + Retry SMART.
  triggerFabricReread();
  [m, f] = await settleBoth(new DOMException("signal timed out", "TimeoutError"), Date.parse("2026-11-11T12:18:00Z"));
  assert.equal(m.colour, "red");
  assert.equal(f.colour, "red");
  assert.equal(m.label, "SMART failed");
  assert.equal(f.label, "SMART failed");
  assert.equal(m.smartText, "FAILED!");
  assert.equal(m.faultBadge, true);
  assert.equal(m.timedOut, true);
  assert.match(m.keptNote || "", /SMART did not answer within 15 s; showing the reading from/);
  assert.match(f.inspectorHtml, /<em>Health<\/em>FAILED!/);
  assert.match(f.inspectorHtml, /SMART did not answer within 15 s; showing the reading from/);
  assert.match(f.inspectorHtml, /id="fabric-smart-retry-button"/);

  // Untouched sibling NVMe bay stays blue "Health not reported".
  const sibling = mainSnapshot(mainSlots[1], null);
  assert.equal(sibling.colour, "blue");
  assert.equal(sibling.label, "Health not reported");
});

test("both pages keep failed SMART entries across unread or unidentified bay reads and drop them on empty or another disk", async () => {
  const uiShared = require("../../app/static/ui_shared_helpers.js");
  const appSource = fs.readFileSync(path.join(__dirname, "../../app/static/app.js"), "utf8");
  const extractApp = (name) => {
    const start = appSource.indexOf(`  function ${name}(`);
    assert.notEqual(start, -1, `missing ${name}`);
    let depth = 0, seen = false;
    for (let i = start; i < appSource.length; i += 1) {
      if (appSource[i] === "{") { depth += 1; seen = true; }
      else if (appSource[i] === "}") { depth -= 1; if (seen && depth === 0) return appSource.slice(start, i + 1); }
    }
    throw new Error(`unterminated ${name}`);
  };

  // 1) Main page pruneSmartSummaryCache + buildSmartNoteText.
  const baseSlot = () => ({
    slot: 0, slot_label: "00", enclosure_id: "enc-nvme", present: true, presence_known: true,
    state: "unknown", non_identify_state: "unknown", health: null,
    device_name: "nvme0n1", serial: "SANITIZED-NVME-000", identity_state: "known",
  });
  const mainState = {
    selectedSystemId: "linux-nvme", selectedEnclosureId: "enc-nvme",
    snapshot: { selected_system_id: "linux-nvme", selected_enclosure_id: "enc-nvme", slots: [baseSlot()] },
    storageViewsRuntime: { views: [] }, smartSummaries: {}, writePolicy: { mode: "read_only" },
  };
  const box = vm.createContext({
    state: mainState, ...uiShared,
    SMART_SUMMARY_CACHE_TTL_MS: 300000, SMART_SUMMARY_REQUEST_TIMEOUT_MS: uiShared.SMART_SUMMARY_REQUEST_TIMEOUT_MS,
    formatTimestamp: (v) => String(v),
    smartSnapshotMatchesSelection: () => true,
    currentSmartPrefetchScopeKey: () => "linux-nvme|enc-nvme",
    getStorageViewSmartCacheKey: () => null,
    smartSummaryAgeMs: () => 0,
    isSmartEntryInFlight: (e) => Boolean(e?.loading || e?.refreshing || e?.queued),
  });
  vm.runInContext(
    ["slotOccupancy", "smartDiskIdentity", "getSmartCacheKey", "pruneSmartSummaryCache", "buildSmartNoteText"].map(extractApp).join("\n")
      + "\nthis.api = { getSmartCacheKey, pruneSmartSummaryCache, buildSmartNoteText };",
    box,
  );
  const failedEntry = { loading: false, refreshing: false, data: { available: true, smart_health_status: "FAILED" }, readAt: Date.parse("2026-11-11T12:00:00Z") };
  const mainKey = box.api.getSmartCacheKey(mainState.snapshot.slots[0]);
  mainState.smartSummaries[mainKey] = failedEntry;
  // Unread bay keeps FAILED in cache, hides it from lookup.
  mainState.snapshot.slots = [{ ...baseSlot(), present: false, presence_known: false, serial: null }];
  box.api.pruneSmartSummaryCache();
  assert.ok(mainState.smartSummaries[mainKey], "main page must keep FAILED entry when bay is unread");
  assert.equal(box.api.getSmartCacheKey(mainState.snapshot.slots[0]), null);
  // Present without ID keeps FAILED in cache, hides it, and states plain fact.
  mainState.snapshot.slots = [{ ...baseSlot(), serial: null, identity_state: "unknown" }];
  box.api.pruneSmartSummaryCache();
  assert.ok(mainState.smartSummaries[mainKey], "main page must keep FAILED entry when disk has no ID");
  assert.match(box.api.buildSmartNoteText(mainState.snapshot.slots[0], null), /no serial or other persistent ID/);
  // Same disk returns -> FAILED entry is still there.
  mainState.snapshot.slots = [baseSlot()];
  box.api.pruneSmartSummaryCache();
  assert.strictEqual(mainState.smartSummaries[box.api.getSmartCacheKey(mainState.snapshot.slots[0])], failedEntry);
  // Read as empty -> FAILED entry pruned.
  mainState.snapshot.slots = [{ ...baseSlot(), present: false, presence_known: true, state: "empty", serial: null }];
  box.api.pruneSmartSummaryCache();
  assert.equal(mainState.smartSummaries[mainKey], undefined);
  // Another disk -> FAILED entry pruned.
  mainState.snapshot.slots = [baseSlot()];
  mainState.smartSummaries[mainKey] = failedEntry;
  mainState.snapshot.slots = [{ ...baseSlot(), serial: "SANITIZED-NVME-999" }];
  box.api.pruneSmartSummaryCache();
  assert.equal(mainState.smartSummaries[mainKey], undefined);

  // 2) Storage Fabric pruneSmartCache + renderSmartSummaryCard.
  const fabricSnap = (slot) => ({
    available: true, platform: "linux", system_id: "linux-nvme", system_label: "linux.example.test",
    selected_enclosure_id: "enc-nvme",
    nodes: [
      { id: "host", kind: "host", label: "linux.example.test", status: "online", metrics: {}, related_slots: [0], raw: {} },
      { id: "bay:0", kind: "bay", label: "Bay 00", status: "unknown", related_slots: [0], metrics: { device_name: slot.device_name }, raw: {} },
    ],
    traces: [{
      id: "bay:0", kind: "bay", label: "Bay 00", status: "unknown", slots: [0], node_ids: ["host", "bay:0"], link_ids: [],
      metrics: { device_name: slot.device_name, serial: slot.serial, path_states: [{ controller: "nvme", state: "unknown", device_name: slot.device_name }] },
      evidence: [],
    }],
    links: [], controllers: [], paths: [], expanders: [], enclosures: [], warnings: [], sources: {}, raw: {},
    snapshot: {
      selected_system_id: "linux-nvme", selected_enclosure_id: "enc-nvme", platform: "linux",
      systems: [{ id: "linux-nvme", label: "linux.example.test" }],
      enclosures: [{ id: "enc-nvme", label: "NVMe Host" }], layout_rows: [[0]], slots: [slot],
    },
  });
  const page = loadFabricPage({ controlled: true, fabric: fabricSnap(baseSlot()) });
  page.state.mode = "disk";
  page.state.selectedTraceId = "bay:0";
  page.state.selectedDiskTraceId = "bay:0";
  page.render();
  page.requests.at(-1).resolve({ available: true, smart_health_status: "FAILED", smart_health_words: "FAILED!" });
  await drainFabricTasks();
  const [fabricKey] = Object.keys(page.state.smartSummaries);
  assert.ok(fabricKey);
  // Present without ID keeps FAILED in cache, shows blue "Health not reported" and plain SMART note.
  const noId = fabricSnap({ ...baseSlot(), serial: null, identity_state: "unknown" });
  page.applyFabric(noId, noId.snapshot);
  page.render();
  assert.ok(page.state.smartSummaries[fabricKey], "fabric page must keep FAILED entry when disk has no ID");
  const [, inspectorNoId] = diskPanels(page);
  assert.match(inspectorNoId, /fabric-selected-bay-hero status-unknown/);
  assert.match(inspectorNoId, /no serial or other persistent ID/);
  // Unread bay keeps FAILED in cache.
  const unread = fabricSnap({ ...baseSlot(), present: false, presence_known: false, serial: null });
  page.applyFabric(unread, unread.snapshot);
  assert.ok(page.state.smartSummaries[fabricKey], "fabric page must keep FAILED entry when bay is unread");
  // Same disk returns -> FAILED is back on screen.
  const back = fabricSnap(baseSlot());
  page.applyFabric(back, back.snapshot);
  page.render();
  assert.match(diskPanels(page)[1], /<em>Health<\/em>FAILED!/);
  // Empty bay drops FAILED.
  const empty = fabricSnap({ ...baseSlot(), present: false, presence_known: true, state: "empty", serial: null });
  page.applyFabric(empty, empty.snapshot);
  assert.equal(page.state.smartSummaries[fabricKey], undefined);
});
