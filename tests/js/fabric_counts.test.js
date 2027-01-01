"use strict";

// Storage Fabric counts (#1997, #2012, #2068, #2040): a counter that was read
// shows beside one that was not, another disk's errors never look like this
// disk's, and a target number is the kernel's own. Every payload is synthetic.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const H = require("./helpers/fabric_topology");

const T = H.loadTopology();
const FIXTURES = require("../fixtures/sas_fabric/topology_generality.json").fixtures;
const VIEW = fs.readFileSync(path.resolve(__dirname, "../../app/static/sas_fabric_view.js"), "utf8");

const SIX = "expander:controller:host6:expander-6:0";
const SEVEN = "expander:controller:host7:expander-7:0";
const COUNTERS = ["invalid_dword_count", "running_disparity_error_count", "loss_of_dword_synchronization_count", "phy_reset_problem_count"];
const fixture = (id) => structuredClone(FIXTURES.find((item) => item.id === id));
const model = (item) => T.buildTopologyModel(item.fabric, item.options || { inventory: item.snapshot });
const phyRow = (item, id, phy) => {
  const { raw } = item.fabric.nodes.find((entry) => entry.id === id);
  return (raw.phys || raw.phy_rows).find((entry) => entry.phy === phy);
};
const unread = (row, ...keys) => {
  for (const key of keys) row[key] = null;
  Object.assign(row, { counter_state: "not_read", not_read: keys });
};
const text = (html) => html.replaceAll("&#39;", "'").replaceAll("&lt;", "<").replaceAll("&gt;", ">").replaceAll("&quot;", "\"").replaceAll("&amp;", "&");
// An inspector's rows as [warn class, label, value].
const rows = (built, ref) => [...(T.detailFor(built, ref)?.html || "").matchAll(/<div class="kv-row([^"]*)"[^>]*><span[^>]*>([^<]*)<\/span><span[^>]*>([^<]*)<\/span>/g)]
  .map(([, tone, label, value]) => [tone.trim(), text(label), text(value)]);
const rowOf = (built, ref, label) => rows(built, ref).find((row) => row[1] === label);

// The page's own renderers, without its event wiring and first read.
function page(fabric, slots = []) {
  const elements = new Map();
  const element = (id) => {
    if (!elements.has(id)) elements.set(id, { innerHTML: "", textContent: "", dataset: {}, classList: { toggle() {} } });
    return elements.get(id);
  };
  const sandbox = vm.createContext({
    URLSearchParams,
    window: { location: { search: "" }, SAS_FABRIC_BOOTSTRAP: { snapshot: { slots }, fabric } },
    document: { getElementById: element, querySelectorAll: () => [] },
  });
  const end = VIEW.indexOf("  elements.modeButtons.forEach((button) => {", VIEW.indexOf("  function render()"));
  H.loadViewCopy(sandbox);
  vm.runInContext(`${VIEW.slice(0, end)}
    window.pageTest = { state, expanderPhyErrorText, renderDiskPathMode, renderFocusStrip, bestDiagnosticNode };
  })();`, sandbox);
  const api = sandbox.window.pageTest;
  return { ...api, strip: () => { api.renderFocusStrip(fabric); return element("fabric-focus-strip").innerHTML; } };
}

// --- #1997: counters read in part -------------------------------------------------

test("a counter that was read shows beside one that was not, in all three places", () => {
  const cases = [
    { name: "one unread, 500 errors", keys: [COUNTERS[3]], count: 500, topology: /500 invalid dword, PHY reset problem not read/, path: "invalid dword 500, disparity 0, loss of sync 0, reset problem not read", tone: "topo-warn" },
    { name: "one unread, no errors", keys: [COUNTERS[3]], count: 0, topology: /no errors read, PHY reset problem not read/, path: "invalid dword 0, disparity 0, loss of sync 0, reset problem not read", tone: "" },
    { name: "none read", keys: COUNTERS, count: null, topology: /counters not read/, path: "Unknown", tone: "" },
    { name: "all read", keys: null, count: 500, topology: /500 invalid dword$/, path: "invalid dword 500, disparity 0, loss of sync 0, reset problem 0", tone: "topo-warn" },
  ];
  for (const { name, keys, count, topology, path: diskPath, tone } of cases) {
    const item = fixture("wide-x4-sata");
    const cable = item.fabric.links.find((link) => link.kind === "controller-expander");
    const near = cable.reported_lanes.source_phys[0];
    const disk = model(item).bays.flatMap((bay) => bay.ports).find((port) => port.phy);
    for (const row of [phyRow(item, disk.expanderId, disk.phy.phy), phyRow(item, cable.source, near)]) {
      row.invalid_dword_count = count;
      if (keys) unread(row, ...keys);
    }
    const built = model(item);
    const chip = rowOf(built, { kind: "node", id: disk.expanderId }, `PHY ${disk.phy.phy}`);
    assert.match(chip[2], topology, `${name}: expander detail`);
    assert.equal(chip[0], tone, `${name}: expander detail tone`);
    const lane = rows(built, { kind: "link", id: cable.id }).find((row) => new RegExp(`PHY ${near}$`).test(row[1]));
    assert.match(lane[2], topology, `${name}: cable line`);
    assert.equal(page(item.fabric).expanderPhyErrorText(phyRow(item, disk.expanderId, disk.phy.phy)), diskPath, `${name}: Disk Path`);
  }
});

test("a chip two controllers read says one thing about a PHY, whichever read it worse", () => {
  const disk = model(fixture("dual-domain-linux")).bays.flatMap((bay) => bay.ports).find((port) => port.phy && port.expanderId === SIX);
  const phy = disk.phy.phy;
  const shown = (mutate) => {
    const item = fixture("dual-domain-linux");
    mutate(item);
    const built = model(item);
    const chip = built.nodes.find((entry) => entry.kind === "expander" && entry.rows?.length > 1);
    return {
      node: rowOf(built, { kind: "node", id: chip.id }, `PHY ${phy}`),
      bay: T.cardFor(built, { kind: "bay", id: disk.bayId }).rows.filter((row) => row.value.includes(`PHY ${phy} `)),
    };
  };
  for (const [good, bad] of [[SIX, SEVEN], [SEVEN, SIX]]) {
    const { node, bay } = shown((item) => { phyRow(item, good, phy).invalid_dword_count = 0; phyRow(item, bad, phy).invalid_dword_count = 150; });
    assert.match(node[2], /150 invalid dword; the 2 observations of this PHY disagree/);
    assert.equal(node[0], "topo-warn");
    assert.ok(bay.length, "the bay names the PHY");
    for (const row of bay) {
      assert.match(row.value, /150 invalid dword; the 2 observations of this PHY disagree/);
      assert.equal(row.warn, "critical");
    }
  }
  // One controller has no row for the PHY: the other's stays, and that is said.
  for (const [gone, left, name] of [[SIX, SEVEN, "host6"], [SEVEN, SIX, "host7"]]) {
    const { node } = shown((item) => {
      phyRow(item, left, phy).invalid_dword_count = 150;
      const { raw } = item.fabric.nodes.find((entry) => entry.id === gone);
      raw.phys = raw.phys.filter((entry) => entry.phy !== phy);
    });
    assert.match(node[2], new RegExp(`150 invalid dword; not read via ${name}$`));
    assert.equal(node[0], "topo-warn");
  }
});

test("a PHY without errors that one controller read in part says so in either order", () => {
  const { phy } = model(fixture("dual-domain-linux")).bays.flatMap((bay) => bay.ports).find((port) => port.phy && port.expanderId === SIX).phy;
  for (const part of [SIX, SEVEN]) {
    const item = fixture("dual-domain-linux");
    for (const id of [SIX, SEVEN]) for (const key of COUNTERS) phyRow(item, id, phy)[key] = 0;
    unread(phyRow(item, part, phy), COUNTERS[3]);
    const built = model(item);
    const chip = built.nodes.find((entry) => entry.kind === "expander" && entry.rows?.length > 1);
    assert.match(rowOf(built, { kind: "node", id: chip.id }, `PHY ${phy}`)[2], /no errors read, PHY reset problem not read/, part);
  }
});

// --- #2012, #2068, #2040: Disk Path ------------------------------------------------

const diagnostics = (devices, targets, counts = {}) => ({
  event_count: 5, error_count: 5, warning_count: 0, retry_count: 0, sense_count: 5, ioc_terminated_count: 0, devices, targets,
  operator_summary: `NAK received on ${devices.join(", ") || `target ${targets.join(", ")}`}: 5 errors, 0 retries`,
  event_table: { rows: devices.map((device, index) => ({ event_id: `mpr-dmesg-${index}`, device, severity: "error", message: "NAK received" })) },
  ...counts,
});

// Three disks on mpr0, on a shelf that counts its bays from 1. The disks in
// bays 02 and 03 have errors; the one in bay 01 has none.
function shelf({ controller = diagnostics(["da1", "da2"], ["2", "10"]), first = {} } = {}) {
  const own = [first, diagnostics(["da1"], ["2"]), diagnostics(["da2"], ["10"])];
  const nodes = [
    { id: "host", kind: "host", label: "synthetic-core", metrics: {}, related_slots: [0, 1, 2], raw: {} },
    { id: "controller:mpr0", kind: "controller", label: "mpr0", metrics: { kernel_diagnostics: controller }, related_slots: [0, 1, 2], raw: {} },
  ];
  const traces = own.map((link, slot) => {
    nodes.push({ id: `bay:${slot}`, kind: "bay", slot, label: `Bay 0${slot + 1}`, metrics: {}, related_slots: [slot], raw: {} });
    return {
      id: `bay:${slot}`, kind: "bay", label: `Bay 0${slot + 1}`, slots: [slot], node_ids: ["host", "controller:mpr0", `bay:${slot}`], link_ids: [],
      metrics: {
        device_name: `da${slot}`, physical_location_known: true,
        path_states: [{ controller: "mpr0", state: "active", device_name: `da${slot}` }],
        mpr_devices: link ? [{ controller: "mpr0", state: "active", member_device_name: `da${slot}`, handle: `000${slot + 1}`, diagnostics: link }] : [],
      },
    };
  });
  const slots = own.map((_, slot) => ({ slot, slot_label: `0${slot + 1}`, device_name: `da${slot}`, present: true }));
  return page({ available: true, platform: "core", nodes, traces, links: [], paths: [], controllers: [{ id: "controller:mpr0", name: "mpr0" }], aliases: [] }, slots);
}

function diskPath(ui, slot) {
  Object.assign(ui.state, { mode: "disk", selectedTraceId: `bay:${slot}`, selectedNodeId: null });
  const html = ui.renderDiskPathMode(ui.state.fabric);
  const at = html.indexOf("disk-path-evidence-stack");
  return { board: at < 0 ? html : html.slice(0, at), evidence: at < 0 ? "" : text(html.slice(at)), facts: [...html.matchAll(/<em>([^<]*)<\/em>([^<]*)<\/span>/g)].map(([, label, value]) => `${label}: ${text(value)}`) };
}

test("a disk without errors says so, and its controller's errors stay in a neutral box", () => {
  const ui = shelf();
  const healthy = diskPath(ui, 0);
  assert.match(healthy.evidence, /Kernel events for this disk on mpr0 active da0: none logged\./);
  assert.match(healthy.evidence, /impact-info"[^>]*>\s*<summary[^>]*>\s*<span[^>]*>Controller events: mpr0</);
  assert.match(healthy.evidence, /Affected disks: Bay 02 \(da1\), Bay 03 \(da2\)</);
  assert.doesNotMatch(healthy.evidence, /Fault Evidence|Path leg|impact-error/);
  assert.equal(healthy.facts.filter((fact) => fact === "Events: none logged").length, 2, "the SAS link card and the disk card");
  // A disk with errors of its own shows those, as before.
  const faulty = diskPath(ui, 1);
  assert.match(faulty.evidence, /impact-error"[^>]*>\s*<summary[^>]*>\s*<span[^>]*>Fault Evidence</);
  assert.match(faulty.evidence, /Path leg: mpr0 active da1</);
  assert.doesNotMatch(faulty.evidence, /Controller events|da2/);
});

test("a disk with only normal kernel lines has no fault box and is not opened before a disk with errors", () => {
  const first = { ...diagnostics(["da0"], ["1"]), error_count: 0, event_count: 2, operator_summary: "Kernel reported 2 MPR/CAM events on da0" };
  const ui = shelf({ controller: diagnostics(["da0", "da1", "da2"], ["1", "2", "10"]), first });
  const { evidence } = diskPath(ui, 0);
  assert.doesNotMatch(evidence, /Fault Evidence/);
  assert.match(evidence, /Affected disks: Bay 02 \(da1\), Bay 03 \(da2\)</);
  Object.assign(ui.state, { mode: "lanes", selectedTraceId: null, selectedNodeId: null });
  assert.match(ui.strip(), /Disk path<\/span>\s*<strong>Bay 02</);
});

test("a disk whose port row is missing says not read, never none", () => {
  const { evidence, facts } = diskPath(shelf({ first: null }), 0);
  assert.match(evidence, /Kernel events for this disk on mpr0 active da0: not read\./);
  assert.ok(facts.includes("Events: not read"));
  assert.doesNotMatch(evidence, /none logged/);
});

test("target numbers are the kernel's own on a shelf that counts from 1", () => {
  const ui = shelf();
  assert.ok(diskPath(ui, 0).facts.includes("Targets: 2, 10"));
  assert.ok(diskPath(ui, 0).facts.includes("Kernel targets: 2, 10"));
  assert.ok(diskPath(ui, 1).facts.includes("Kernel targets: 2"));
  // The bays beside them keep the printed numbers.
  assert.match(diskPath(ui, 1).board, /Bay 02/);
});

test("the Disk path shortcut names the open bay", () => {
  const ui = shelf();
  const shortcut = () => /Disk path<\/span>\s*<strong>([^<]*)</.exec(ui.strip())[1];
  Object.assign(ui.state, { mode: "lanes", selectedTraceId: null, selectedNodeId: null });
  assert.equal(shortcut(), "Bay 02", "no bay is open: the first disk with errors");
  for (const [mode, trace, node, name] of [["disk", "bay:2", null, "Bay 03"], ["trace", "bay:0", null, "Bay 01"], ["trace", null, "bay:2", "Bay 03"]]) {
    Object.assign(ui.state, { mode, selectedTraceId: trace, selectedNodeId: node });
    assert.equal(shortcut(), name, `${mode} ${trace || node}`);
  }
});

test("normal controller messages point at no fault; text nobody knows is a yellow one", () => {
  const messages = { devices: [], targets: [], sense_count: 0, operator_summary: "Kernel reported 2 MPR/CAM events", event_count: 2, error_count: 0 };
  const healthy = shelf({ controller: diagnostics([], [], messages) });
  assert.equal(healthy.bestDiagnosticNode(healthy.state.fabric), null);
  assert.doesNotMatch(healthy.strip(), /Fault focus/);
  assert.equal(diskPath(healthy, 0).evidence, "");
  const unknown = shelf({ controller: diagnostics([], [], { ...messages, warning_count: 1 }) });
  assert.match(unknown.strip(), /tone-warning"[^>]*>\s*<span>Fault focus/);
  assert.match(diskPath(unknown, 0).evidence, /Affected disks: none named/);
  assert.match(shelf().strip(), /tone-error"[^>]*>\s*<span>Fault focus/);
});
