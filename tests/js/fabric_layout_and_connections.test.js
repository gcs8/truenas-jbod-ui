"use strict";

// Behaviour tests for Storage Fabric layout and Connections clarity:
// #2019-1 (rename box), #2019-4 (Connections names whose bays are shown on
// storage views), #2019-8 (Related Traces 'Showing 24 of N'), #2019-9 & #1922-6
// (Diagnostics event table column fit and scroll cue).

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/app.js"), "utf8");
const FABRIC_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/sas_fabric_view.js"), "utf8");
const STYLE = fs.readFileSync(path.join(ROOT, "app/static/style.css"), "utf8");

function functionSource(source, name) {
  const start = source.indexOf(`function ${name}(`);
  if (start === -1) return null;
  const parametersEnd = source.indexOf(")", start);
  const bodyStart = source.indexOf("{", parametersEnd);
  let depth = 0;
  let quote = null;
  let lineComment = false;
  let blockComment = false;
  for (let i = bodyStart; i < source.length; i += 1) {
    const ch = source[i];
    const next = source[i + 1];
    if (lineComment) {
      lineComment = ch !== "\n";
      continue;
    }
    if (blockComment) {
      if (ch === "*" && next === "/") {
        blockComment = false;
        i += 1;
      }
      continue;
    }
    if (quote) {
      if (ch === "\\") i += 1;
      else if (ch === quote) quote = null;
      continue;
    }
    if (ch === "/" && next === "/") {
      lineComment = true;
      i += 1;
      continue;
    }
    if (ch === "/" && next === "*") {
      blockComment = true;
      i += 1;
      continue;
    }
    if (ch === "'" || ch === '"' || ch === "`") {
      quote = ch;
      continue;
    }
    if (ch === "{") depth += 1;
    else if (ch === "}") {
      depth -= 1;
      if (depth === 0) return source.slice(start, i + 1);
    }
  }
  assert.fail(`function ${name} must have a complete body`);
}

function loadAppConnections({ storageView = null, virtual = false } = {}) {
  const names = [
    "escapeHtml",
    "sasFabricList",
    "sasFabricSortedSlots",
    "sasFabricNodeMap",
    "sasFabricDisplayLabel",
    "sasFabricClassToken",
    "sasFabricItemClasses",
    "sasFabricNodeMeta",
    "sasFabricEnclosureLabel",
    "sasFabricBaysAreVirtual",
    "sasFabricBayGridCell",
    "renderSasFabricBayChips",
    "renderSasFabricMap",
  ].filter((n) => functionSource(APP_SOURCE, n) !== null);
  const state = {
    selectedSlot: null,
    selectedStorageViewRuntimeId: storageView ? storageView.id : null,
    layoutRows: [[0, 1, 2, 3]],
    snapshot: {
      selected_enclosure_id: "enc-front",
      selected_enclosure_label: "Front 60-Bay Chassis",
      selected_profile: { layout_mode: "top-loader", latch_edge: "front", edge_label: "System front / latch edge" },
      enclosures: [{ id: "enc-front", label: "Front 60-Bay Chassis" }],
      slots: [0, 1, 2, 3].map((slot) => ({ slot, state: "healthy", physical_location_known: !virtual })),
    },
    sasFabric: { open: true, data: null, selectedTraceId: null, selectedNodeId: null },
  };
  const sandbox = vm.createContext({
    Array,
    Map,
    Math,
    Number,
    Object,
    Set,
    String,
    state,
    getSelectedStorageViewRuntime: () => storageView,
    buildViewProfile: () => state.snapshot.selected_profile,
    activeLayoutRows: () => state.layoutRows,
    buildChassisGeometry: () => ({ layoutMode: "top-loader", latchEdge: "front" }),
    buildLayoutGridRows: (rows) => rows.map((slots) => ({ slots, groups: [slots] })),
    formatSlotLabel: (n) => String(n).padStart(2, "0"),
    sasFabricSelectedSlotSet: () => new Set(),
    sasFabricViewSlotForBay: () => null,
    sasFabricListExpanded: () => false,
    renderSasFabricExpandToggle: () => "",
    sasFabricSelectionTouchesNode: () => false,
    sasFabricSelectionTouchesSlots: () => false,
    formatSasFabricKind: (k) => String(k),
    isStorageFabricPayload: () => false,
    fabricCountState: () => "complete",
    sasFabricCountsIncomplete: () => false,
    sasFabricCountsUnvouched: () => false,
    sasFabricInventoryBaySlots: () => [],
    sasFabricCountPhrase: (_f, _d, count, noun) => `${count} ${noun}${count === 1 ? "" : "s"}`,
    renderSasFabricNodeButton: (node) => `<button>${node.label}</button>`,
    renderSasFabricLane: () => '<section class="sas-fabric-lane"></section>',
    renderSasFabricInventoryGroup: () => "",
    sasFabricNoControllerText: () => ({ meta: "0 controllers", message: "No controllers." }),
  });
  vm.runInContext(
    `${names.map((n) => functionSource(APP_SOURCE, n)).join("\n")}\nthis.__loaded = { ${names.join(", ")} };`,
    sandbox,
    { filename: "connections-enclosure-label.behavior.js" },
  );
  return sandbox.__loaded;
}

function loadFabricPage(traceCount) {
  const slots = Array.from({ length: traceCount }, (_, i) => i);
  const controller = { id: "controller:hba0", kind: "controller", label: "HBA 0", status: "online", related_slots: slots, metrics: {}, raw: {} };
  const traces = slots.map((slot) => ({
    id: `bay:${slot}`,
    kind: "bay",
    label: `Bay ${String(slot).padStart(2, "0")}`,
    slots: [slot],
    node_ids: [controller.id, `bay:${slot}`],
    link_ids: [],
    metrics: { physical_location_known: true },
  }));
  const fabric = { available: true, platform: "core", nodes: [controller], traces, links: [], controllers: [{ id: controller.id, name: "hba0" }], aliases: {} };
  const elements = new Map();
  const sandbox = vm.createContext({
    URLSearchParams,
    window: { location: { search: "" }, SAS_FABRIC_BOOTSTRAP: { snapshot: { slots: [] }, fabric } },
    document: {
      getElementById(id) {
        if (!elements.has(id)) elements.set(id, { innerHTML: "", textContent: "" });
        return elements.get(id);
      },
      querySelectorAll: () => [],
    },
  });
  const end = FABRIC_SOURCE.indexOf("  elements.modeButtons.forEach((button) => {", FABRIC_SOURCE.indexOf("  function render()"));
  assert.ok(end > 0);
  require("./helpers/fabric_topology").loadViewCopy(sandbox);
  vm.runInContext(`${FABRIC_SOURCE.slice(0, end)}
    state.selectedTraceId = null;
    state.selectedNodeId = "controller:hba0";
    window.renderTest = { renderTraceMode, renderInspector, state };
  })();`, sandbox);
  return { ...sandbox.window.renderTest, fabric, elements };
}

test("Connections on an NVMe or boot view names the enclosure whose bays are shown (#2019-4)", () => {
  const fabric = {
    available: true,
    selected_enclosure_id: "enc-front",
    selected_enclosure_label: "Front 60-Bay Chassis",
    controllers: [{ id: "controller:hba0", name: "hba0", related_slots: [0, 1] }],
    nodes: [{ id: "host", kind: "host", label: "Host" }],
    paths: [],
  };
  const onBootView = loadAppConnections({
    storageView: { id: "boot-doms", label: "Demo Boot Modules", kind: "boot_devices" },
  });
  const mapHtml = onBootView.renderSasFabricMap(fabric);
  assert.match(mapHtml, /sas-fabric-enclosure-scope-note/);
  assert.match(mapHtml, /Front 60-Bay Chassis/);
  assert.match(mapHtml, /Demo Boot Modules/);

  const bayHtml = onBootView.renderSasFabricBayChips([0, 1]);
  assert.match(bayHtml, /Front 60-Bay Chassis/);

  // Without bay data the numbers only count the disks, so nothing may call them bays.
  const virtual = loadAppConnections({ storageView: { id: "boot-doms", label: "Demo Boot Modules" }, virtual: true });
  assert.match(virtual.renderSasFabricMap(fabric), /Showing the disks, not their bays, of &quot;Front 60-Bay Chassis&quot;/);
  assert.doesNotMatch(virtual.renderSasFabricBayChips([0, 1]), /Front 60-Bay Chassis/);

  const onLiveEnclosure = loadAppConnections({ storageView: null });
  const liveMapHtml = onLiveEnclosure.renderSasFabricMap(fabric);
  assert.doesNotMatch(liveMapHtml, /sas-fabric-enclosure-scope-note/);
  const liveBayHtml = onLiveEnclosure.renderSasFabricBayChips([0, 1]);
  assert.match(liveBayHtml, /<span class="sas-fabric-bay-edge-label">System front \/ latch edge<\/span>/);
});

test("Related Traces states how many traces are shown when capped (#2019-8)", () => {
  const capped = loadFabricPage(30);
  const traceHtml = capped.renderTraceMode(capped.fabric);
  assert.equal((traceHtml.match(/class="fabric-trace-summary/g) || []).length, 24);
  assert.match(traceHtml, /Showing 24 of 30/);

  capped.renderInspector(capped.fabric);
  const inspectorHtml = capped.elements.get("fabric-inspector-body").innerHTML;
  assert.equal((inspectorHtml.match(/class="fabric-trace-summary/g) || []).length, 16);
  assert.match(inspectorHtml, /Showing 16 of 30/);

  const small = loadFabricPage(10);
  const smallTraceHtml = small.renderTraceMode(small.fabric);
  assert.equal((smallTraceHtml.match(/class="fabric-trace-summary/g) || []).length, 10);
  assert.doesNotMatch(smallTraceHtml, /Showing \d+ of/);
  small.renderInspector(small.fabric);
  assert.doesNotMatch(small.elements.get("fabric-inspector-body").innerHTML, /Showing \d+ of/);
});

test("Storage Fabric rename box stacks input full-width above actions (#2019-1)", () => {
  assert.match(STYLE, /\.fabric-alias-row\.is-editing\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)/);
  assert.match(STYLE, /\.fabric-alias-editor\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)\s*;/);
});

test("Diagnostics event table fits 1600 px, keeps Type clear at 390 px, and shows scroll cues (#2019-9, #1922-6)", () => {
  const tableBlock = /\.fabric-diagnostic-table\s*\{([^}]*)\}/.exec(STYLE)?.[1] || "";
  const minWidth = Number(/min-width:\s*(\d+)px/.exec(tableBlock)?.[1] || 0);
  assert.ok(minWidth > 390 && minWidth <= 960, `expected table min-width in (390, 960], got ${minWidth}`);

  const colWidth = (n) => {
    const pattern = n === 1
      ? /\.fabric-diagnostic-table\s+th:first-child[^{]*\{([^}]*)\}/
      : new RegExp(`\\.fabric-diagnostic-table\\s+th:nth-child\\(${n}\\)[^{]*\\{([^}]*)\\}`);
    return Number(/width:\s*(\d+)px/.exec(pattern.exec(STYLE)?.[1] || "")?.[1] || 0);
  };
  const firstThree = colWidth(1) + colWidth(2) + colWidth(3);
  assert.ok(firstThree > 0 && firstThree <= 302, `first 3 columns (${firstThree} px) must fit inside 302 px at 390 px viewport`);

  const wrapBlock = /\.fabric-diagnostic-raw\s+\.fabric-diagnostic-table-wrap\s*\{([^}]*)\}/.exec(STYLE)?.[1] || "";
  assert.match(wrapBlock, /linear-gradient\(/, "table wrap must provide visual scroll cues");
  assert.match(wrapBlock, /scrollbar-width:\s*thin/, "table wrap must keep thin scrollbar visible");
});
