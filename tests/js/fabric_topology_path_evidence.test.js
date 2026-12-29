"use strict";

// What the Topology checks, the status chip and Disk Path may say of a path,
// a disk and a shelf: only what the source that reported it said (#1994,
// #2038, #1995, #2014). Payloads are the Python builder's own fixtures.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const H = require("./helpers/fabric_topology");

const T = H.loadTopology();
const CASES = H.producerCases();
const GENERALITY = JSON.parse(fs.readFileSync(path.join(H.ROOT, "tests/fixtures/sas_fabric/topology_generality.json"), "utf8")).fixtures;
const VIEW = path.join(H.ROOT, "app/static/sas_fabric_view.js");

const checksOf = (model, id) => Array.from(model.checks).filter((check) => check.id === id || check.id.startsWith(`${id}:`));
const textOf = (checks) => checks.map((check) => `${check.status}: ${[...check.lines, ...check.notes].join(" | ")}`).join("\n");
const statuses = (checks) => checks.map((check) => check.status);
const generality = (id) => structuredClone(GENERALITY.find((item) => item.id === id));

// The CORE cascade with every path good but the ones a test sets by bay.
function core(states = {}) {
  const data = structuredClone(CASES.core_cascade);
  for (const trace of data.fabric.traces.filter((item) => item.kind === "bay")) {
    trace.metrics.path_states.forEach((state, index) => { state.state = (states[trace.slots[0]] || ["active", "passive"])[index]; });
  }
  return data;
}
const build = (data) => T.buildTopologyModel(data.fabric, { inventory: data.snapshot });

function page(fabric, snapshot = { slots: [] }, offline = false) {
  const elements = new Map();
  const element = () => ({ innerHTML: "", textContent: "", dataset: {}, className: "", title: "", closest: () => null });
  const sandbox = vm.createContext({
    URLSearchParams, setTimeout: () => 0, clearTimeout: () => {},
    window: { location: { search: "" }, clearTimeout: () => {}, setTimeout: () => 0, SAS_FABRIC_BOOTSTRAP: { snapshot, fabric, offline } },
    document: { getElementById: (id) => elements.get(id) || elements.set(id, element()).get(id), querySelectorAll: () => [] },
  });
  for (const name of ["sas_fabric_transport.js", "sas_fabric_topology_layout.js", "sas_fabric_topology_ui.js", "sas_fabric_topology_evidence.js", "sas_fabric_topology.js", "sas_fabric_view_copy.js"]) {
    const file = path.join(H.ROOT, "app/static", name);
    vm.runInContext(fs.readFileSync(file, "utf8"), sandbox, { filename: file });
  }
  const source = fs.readFileSync(VIEW, "utf8");
  const end = source.indexOf("  elements.modeButtons.forEach((button) => {", source.indexOf("  function render()"));
  vm.runInContext(`${source.slice(0, end)}\nwindow.testApi = { state, elements, renderStatus, branchSeedsForDiskTrace, renderDiskPathBranch };\n})();`, sandbox, { filename: VIEW });
  return sandbox.window.testApi;
}

// The Disk Path card that names the shelf's expander, for each path of a bay.
function expanderCards(fabric, bayId) {
  const api = page(fabric);
  const trace = fabric.traces.find((item) => item.id === bayId);
  return Array.from(api.branchSeedsForDiskTrace(trace, fabric), (seed) => {
    const cells = api.renderDiskPathBranch(seed, trace, fabric, 0).split('<div class="disk-path-card-cell">');
    return cells[4];
  });
}

// ---- #1994: a pass needs positive evidence -----------------------------------

test("only a path state that says the path works passes; a failed one names its printed bay", () => {
  assert.deepEqual(statuses(checksOf(build(core()), "path-states")), ["pass"]);
  // GEOM's Active/Read mode is a healthy multipath.
  assert.deepEqual(statuses(checksOf(build(core({ 3: ["active", "read"] })), "path-states")), ["pass"]);
  for (const word of ["fail", "fault", "faulted", "offline", "degraded", "unavail", "missing", "lost", "removed"]) {
    const model = build(core({ 3: ["active", word], 6: ["active", word] }));
    const found = checksOf(model, "path-states");
    assert.deepEqual(statuses(found), ["critical"], `${word}: ${textOf(found)}`);
    assert.match(textOf(found), new RegExp(`mpr1: 6 passive, 2 ${word} \\(Bays 03, 06\\)`));
    assert.doesNotMatch(textOf(found), /mpr0/, "the good HBA is not in the critical line");
    assert.match(JSON.stringify(T.cardFor(model, { kind: "node", id: "controller:mpr1" })), /2 disk paths failed or missing via mpr1: Bays 03, 06/);
  }
  for (const word of ["new", "inactive", "present", "mixed", "constructor"]) {
    const found = checksOf(build(core({ 3: ["active", word] })), "path-states");
    assert.deepEqual(statuses(found), ["not_read"], `${word}: ${textOf(found)}`);
    assert.match(textOf(found), new RegExp(`mpr1: 1 ${word} \\(Bay 03\\)`));
    assert.match(textOf(found), /Partial: 15 of 16 path states read/);
  }
});

test("a failed path beside an unread one keeps both", () => {
  const found = checksOf(build(core({ 1: ["active", "unknown"], 3: ["active", "offline"] })), "path-states");
  assert.deepEqual(statuses(found), ["critical", "not_read"], textOf(found));
  assert.match(textOf(found.slice(0, 1)), /1 offline \(Bay 03\)/);
  assert.doesNotMatch(textOf(found.slice(0, 1)), /not read/);
});

test("the critical line uses the number the chassis prints, and the shelf where two bays share one", () => {
  const data = core({ 3: ["active", "offline"] });
  const bay = data.fabric.nodes.find((node) => node.id === "bay:3");
  bay.label = "Bay 17";
  assert.match(textOf(checksOf(build(data), "path-states")), /1 offline \(Bay 17\)/);
  data.fabric.nodes.find((node) => node.id === "bay:6").label = "Bay 17";
  assert.match(textOf(checksOf(build(data), "path-states")), /1 offline \([^()]+ Bay 17\)/);
  bay.alias = "Boot spare";
  data.snapshot.slots.find((slot) => slot.slot === 3).slot_label = "17";
  assert.match(textOf(checksOf(build(data), "path-states")), /Bay 17 \(Boot spare\)/);
});

test("bays are named in the order of their numbers", () => {
  const data = core({ 3: ["active", "offline"], 6: ["active", "offline"] });
  data.fabric.nodes.find((node) => node.id === "bay:3").label = "Bay 10";
  data.fabric.nodes.find((node) => node.id === "bay:6").label = "Bay 9";
  assert.match(textOf(checksOf(build(data), "path-states")), /2 offline \(Bays 9, 10\)/);
});

test("a source's disk health is no path evidence: a sick disk is a sick disk, not a path", () => {
  // The builder's own shelf, graded by its producer; the empty bay is not graded.
  const shelf = build(structuredClone(CASES.quantastor_health));
  assert.deepEqual(statuses(checksOf(shelf, "path-states")), ["not_read"]);
  const real = checksOf(shelf, "disk-health");
  assert.deepEqual(statuses(real), ["critical", "warning", "not_read"], textOf(real));
  assert.match(textOf(real.slice(0, 1)), /^critical: Bay 05: the source reports the disk as "1 fault"$/);
  assert.match(textOf(real.slice(1, 2)), /^warning: Bay 04: the source reports the disk as "predicted failure"$/);
  assert.match(textOf(real.slice(2)), /Bay 06: the source reports no health for the disk/);
  assert.match(T.renderTopology(shelf), /Wiring and disk checks <span class="subtle">1 critical · 1 warning/);
  assert.match(JSON.stringify(T.cardFor(shelf, { kind: "bay", id: "bay:4" })), /not a path or cable fault/);
  assert.equal([...shelf.flags.keys()].some((key) => key.startsWith("node:")), false, "no source or shelf is blamed for a sick disk");
  // Good, and nothing else, passes; a grade that is not in the payload is not guessed.
  const regrade = (grade) => {
    const data = structuredClone(CASES.quantastor_health);
    for (const trace of data.fabric.traces) for (const state of trace.metrics.path_states || []) Object.assign(state, { state: "ok", health_grade: grade, health_text: "ok" });
    return checksOf(build(data), "disk-health");
  };
  assert.equal(textOf(regrade("good")), "pass: 6 ok");
  for (const grade of ["unknown", "not_read", undefined, "constructor"]) assert.deepEqual(statuses(regrade(grade)), ["not_read"], grade);
  // An ungraded disk is not counted among the good ones.
  const one = structuredClone(CASES.quantastor_health);
  for (const trace of one.fabric.traces) for (const state of trace.metrics.path_states || []) Object.assign(state, { health_grade: trace.id === "bay:1" ? "unknown" : "good", health_text: "ok" });
  assert.match(textOf(checksOf(build(one), "disk-health")), /Partial: 5 of 6 disks read and as expected/);
  // A platform that reports no health of this kind gets no such check.
  assert.deepEqual(checksOf(build(core()), "disk-health"), []);
});

test("a bay that holds a disk, or may hold one, without a health is a gap and never a pass", () => {
  for (const [change, says] of [
    [{ path_states: [] }, /Bay 02 \(holds a disk; its health is not in the payload\)/],
    [{ path_states: [], not_read: ["path_states"] }, /Bay 02 \(past the producer's path limit\)/],
    [{ path_states: [], unknown: true }, /Bay 02 \(whether it holds a disk is not read\)/],
  ]) {
    const data = structuredClone(CASES.quantastor_health);
    for (const trace of data.fabric.traces) for (const state of trace.metrics.path_states || []) Object.assign(state, { health_grade: "good", health_text: "ok" });
    const { unknown, ...metrics } = change;
    Object.assign(data.fabric.traces.find((trace) => trace.id === "bay:1").metrics, metrics);
    if (unknown) {
      const bay = data.fabric.nodes.find((node) => node.id === "bay:1");
      for (const record of [bay.metrics, bay.raw]) for (const key of Object.keys(record)) if (/present|occup|device|disk/.test(key)) delete record[key];
      data.snapshot.slots = data.snapshot.slots.filter((slot) => slot.slot !== 1);
    }
    const found = checksOf(build(data), "disk-health");
    assert.deepEqual(statuses(found), ["not_read"], textOf(found));
    assert.match(textOf(found), /Partial: 5 disks read and as expected/);
    assert.match(textOf(found), says);
  }
});

// ---- #2038: a handle is named only with the HBA that reported it --------------

test("a disputed handle is named with the HBA that disputes it, in either order", () => {
  const disputed = (marked, reverse) => {
    const { fabric, inventory } = H.dualPortBoard();
    const chips = fabric.nodes.filter((node) => node.kind === "expander");
    for (const chip of chips) { chip.raw_id = H.sasAddress(0xb00); chip.label = chip.raw_id; }
    fabric.expanders = chips.map((chip) => ({ id: chip.id, controller_id: chip.controller_id, sas_address: chip.raw_id, dev_handle: "0009", parent: "0001", phys: [{ phy: "7", device: "SAS Target", dev_handle: "0012", speed: "12.0" }] }));
    fabric.controllers = ["mpr0", "mpr1"].map((name) => ({ id: `controller:${name}`, name, phy_rows: [], mpr_lists: { expanders: "read", devices: "read", enclosures: "read" }, ambiguous_device_handles: marked.includes(name) ? ["0012"] : [] }));
    const trace = fabric.traces.find((item) => item.id === "bay:0");
    trace.metrics.mpr_devices = ["mpr0", "mpr1"].map((name, index) => ({ controller: name, state: ["active", "passive"][index], handle: "0012", parent: "0009", expander_ids: [chips[index].id], mpr_device: "SAS Target", sas_address: H.sasAddress(0xc00 + index) }));
    if (reverse) { trace.metrics.mpr_devices.reverse(); trace.metrics.path_states.reverse(); }
    const model = T.buildTopologyModel(fabric, { inventory });
    return JSON.stringify(T.cardFor(model, { kind: "port", id: "bay:0#0" })) + JSON.stringify(T.cardFor(model, { kind: "port", id: "bay:0#1" }));
  };
  for (const [marked, named] of [[["mpr1"], ["mpr1"]], [["mpr0"], ["mpr0"]], [["mpr0", "mpr1"], ["mpr0", "mpr1"]]]) {
    for (const reverse of [false, true]) {
      const text = disputed(marked, reverse);
      assert.match(text, /which disk is on it is not read/, "the owner stays disputed");
      const blamed = [...new Set([...text.matchAll(/device handle 0012 names more than one device of (mpr\d)/g)].map((match) => match[1]))].sort();
      assert.deepEqual(blamed, named, `${marked} reversed ${reverse}: ${text}`);
    }
  }
});

// ---- #1995: Disk Path names the expander the disk's own port is on ------------

test("a cascaded shelf's disk is shown on its own expander whatever order the ids sort in", () => {
  const bottom = generality("cascade3-bottom").fabric;
  const trace = bottom.traces.find((item) => item.metrics.path_states?.some((state) => state.sas_transport_port_id));
  const own = bottom.raw.sas_transport_port_index[trace.metrics.path_states[0].sas_transport_port_id].owner_id;
  const others = bottom.nodes.filter((node) => node.kind === "expander" && node.id !== own);
  assert.equal(others.length, 2);
  for (const reverse of [false, true]) {
    if (reverse) trace.node_ids.reverse();
    const [card] = expanderCards(bottom, trace.id);
    const node = bottom.nodes.find((item) => item.id === own);
    assert.ok(card.includes(`data-fabric-node="${own}"`), card);
    assert.ok(card.includes(node.display_label || node.label));
    assert.match(card, new RegExp(`SAS level</em>${node.raw.sas_level}<`));
    for (const other of others) assert.ok(!card.includes(other.id) && !card.includes(other.raw_id), other.id);
  }
});

test("a direct HBA port and an unresolved reference name no expander", () => {
  const load = () => {
    const { fabric } = generality("cascade3-bottom");
    const trace = fabric.traces.find((item) => item.metrics.path_states?.some((state) => state.sas_transport_port_id));
    return { fabric, trace, port: fabric.raw.sas_transport_port_index[trace.metrics.path_states[0].sas_transport_port_id] };
  };
  const direct = load();
  const hba = direct.fabric.nodes.find((node) => node.kind === "controller");
  const rows = hba.raw.phys || hba.raw.phy_rows;
  direct.port.owner_id = hba.id;
  direct.port.phy_names = [rows[0].name];
  const [onHba] = expanderCards(direct.fabric, direct.trace.id);
  assert.match(onHba, new RegExp(`Expander</em>none: the disk's port is on ${hba.label}`));
  const unresolved = load();
  unresolved.port.owner_id = "expander:gone";
  const [unread] = expanderCards(unresolved.fabric, unresolved.trace.id);
  assert.match(unread, /Expander<\/em>not read/);
  for (const card of [onHba, unread]) assert.doesNotMatch(card, /data-fabric-node="expander|SAS level/);
});

test("each of two branches names its own expander, and a CORE row that names none borrows none", () => {
  const { fabric } = structuredClone(CASES.core_cascade);
  const trace = fabric.traces.find((item) => item.id === "bay:6");
  const ids = trace.metrics.mpr_devices.map((row) => row.expander_ids[0]);
  assert.notEqual(ids[0], ids[1]);
  expanderCards(fabric, "bay:6").forEach((card, index) => assert.ok(card.includes(`data-fabric-node="${ids[index]}"`), card));
  trace.metrics.mpr_devices[1].expander_ids = [];
  const cards = expanderCards(fabric, "bay:6");
  assert.ok(cards[0].includes(ids[0]));
  assert.match(cards[1], /Expander<\/em>not read/);
  assert.doesNotMatch(cards[1], /data-fabric-node="expander/);
});

// ---- #2014: loaded data is not healthy storage --------------------------------

test("the chip says data loaded, and says critical on every tab while a check is", () => {
  const chip = (data, mode, offline = false) => {
    const api = page({ ...data.fabric, warnings: [] }, data.snapshot, offline);
    api.state.mode = mode;
    api.renderStatus();
    return { text: api.elements.apiChip.textContent, tone: api.elements.apiChip.className, status: api.elements.statusText.textContent };
  };
  for (const mode of ["topology", "disk"]) {
    const good = chip(core(), mode);
    assert.equal(good.text, "STORAGE DATA LOADED");
    assert.equal(good.tone, "status-chip ok");
    assert.doesNotMatch(good.status, /critical/i);
    const bad = chip(core({ 3: ["active", "offline"] }), mode);
    assert.equal(bad.text, "STORAGE DATA LOADED · 1 CRITICAL");
    assert.equal(bad.tone, "status-chip error");
    assert.match(bad.status, /Critical: mpr1: 7 passive, 1 offline \(Bay 03\)\./);
  }
  // A saved copy cannot refresh, but shows what it holds.
  assert.deepEqual(chip(core(), "topology", true), { text: "Saved map", tone: "status-chip", status: "This offline copy shows a saved connection map. It cannot refresh." });
  const saved = chip(core({ 3: ["active", "offline"] }), "topology", true);
  assert.equal(saved.text, "Saved map · 1 CRITICAL");
  assert.match(saved.status, /cannot refresh\. Critical: mpr1: 7 passive, 1 offline \(Bay 03\)\./);
  // A long list is short on the status line and whole in the check.
  const many = core(Object.fromEntries(H.range(0, 8).map((slot) => [slot, ["active", "offline"]])));
  assert.match(chip(many, "topology").status, /Critical: mpr1: 8 offline \(Bays 00, 01, 02 and 5 more\)\./);
  assert.match(textOf(checksOf(build(many), "path-states")), /8 offline \(Bays 00, 01, 02, 03, 04, 05, 06, 07\)/);
  // Special replacement tokens such as $& in a bay name stay literal when shortened (#1994).
  const dollar = core(Object.fromEntries(H.range(0, 6).map((slot) => [slot, ["active", "offline"]])));
  dollar.fabric.nodes.find((node) => node.id === "bay:0").alias = "A$&B";
  const note = T.criticalNote(dollar.fabric, dollar.snapshot);
  assert.equal(note.text, " Critical: mpr1: 6 offline (Bay 00 (A$&B), Bay 01, Bay 02 and 3 more), 2 passive.");
});
