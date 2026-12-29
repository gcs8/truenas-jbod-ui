"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const { SKIP_REASON, currentSourceDemo } = require("./current_source_demo");

const GENERATED_DEMO = currentSourceDemo();
const SOURCES = [
  ["live asset", fs.readFileSync(path.join(ROOT, "app/static/app.js"), "utf8")],
  ["generated public demo", GENERATED_DEMO],
];

function functionSource(source, name) {
  const start = source.indexOf(`function ${name}(`);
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

function loadRenderer(source) {
  const sandbox = vm.createContext({});
  const script = [
    functionSource(source, "escapeHtml"),
    functionSource(source, "sasFabricClassToken"),
    functionSource(source, "renderMultipathPills"),
    "this.__renderMultipathPills = renderMultipathPills;",
  ].join("\n");
  vm.runInContext(script, sandbox, { filename: "multipath-render-hygiene.behavior.js" });
  return sandbox.__renderMultipathPills;
}

for (const [label, source] of SOURCES) {
  test(`${label} bounds the multipath state class token and escapes its label`, { skip: source === null && SKIP_REASON }, () => {
    const renderMultipathPills = loadRenderer(source);
    const html = renderMultipathPills([
      {
        device_name: "path-a",
        state: 'active" data-unsafe="yes',
        controller_label: "Controller A",
      },
    ]);

    assert.doesNotMatch(html, /\sdata-unsafe=/);
    assert.match(html, /class="topology-pill path-state-[a-z0-9_-]+"/);
    // #1112 review: a path pill is a closed disclosure button by default.
    assert.match(html, /<button type="button" class="topology-pill [^"]+" data-path-pill="[^"]*" aria-expanded="false">/);
    assert.doesNotMatch(html, /<div class="topology-pill/);
    // #1112: the cut-off detail repeats in an escaped title.
    assert.match(html, /<small title="ACTIVE&quot; DATA-UNSAFE=&quot;YES \/ Controller A">ACTIVE&quot; DATA-UNSAFE=&quot;YES \/ Controller A<\/small>/);
  });
}

const LIVE_SOURCE = SOURCES[0][1];

function renderCorePaths({ count, geomRead, saved, limited = false }) {
  const multipathContext = { innerHTML: "" };
  const snapshot = geomRead === undefined ? {} : { geom_provider_read: geomRead };
  const state = { snapshot, snapshotMode: saved };
  const sandbox = vm.createContext({ currentPlatform: () => "core", multipathContext, state });
  vm.runInContext(["escapeHtml", "renderMultipathContext"].map((name) => functionSource(LIVE_SOURCE, name)).join("\n"), sandbox);
  const slot = { present: true, multipath: null };
  if (count) slot.observed_paths = { source: "core_ses", members: Array(count).fill({}), limited };
  sandbox.renderMultipathContext(slot);
  return multipathContext.innerHTML;
}

test("one observed CORE path retains the single-path wording for live and saved bays", () => {
  for (const geomRead of [true, false]) {
    assert.match(renderCorePaths({ count: 1, geomRead, saved: false }), /This disk has a single path\./);
    assert.match(renderCorePaths({ count: 1, geomRead, saved: true }), /This disk had a single path when the copy was saved\./);
  }
});

test("CORE direct paths distinguish an empty provider read from an unread or legacy source", () => {
  for (const saved of [false, true]) {
    for (const count of [0, 2]) {
      for (const geomRead of [true, false, undefined]) {
        const html = renderCorePaths({ count, geomRead, saved });
        if (count) assert.match(html, /Observed paths: 2\./);
        else assert.match(html, /Direct paths not read\./);
        assert.equal(html.includes("No named GEOM provider reported"), geomRead === true);
        assert.equal(html.includes("GEOM provider not read"), geomRead === false);
        if (geomRead === undefined) assert.match(html, /GEOM provider read status unknown/i);
        assert.equal(html.includes("when the copy was saved"), saved);
        assert.doesNotMatch(html, /single path|healthy|degraded/i);
      }
    }
    assert.match(renderCorePaths({ count: 2, geomRead: true, saved, limited: true }), /Path evidence limited\./);
  }
});

function loadLiveSlotTileRenderer(source) {
  const sandbox = vm.createContext({});
  const script = [
    "function isPlaceholderHintLabel() { return false; }",
    functionSource(source, "escapeHtml"),
    functionSource(source, "stateLabel"),
    functionSource(source, "slotPrimaryLabel"),
    functionSource(source, "liveSlotSecondaryLabel"),
    functionSource(source, "buildLiveSlotTileMarkup"),
    "this.__buildLiveSlotTileMarkup = buildLiveSlotTileMarkup;",
  ].join("\n");
  vm.runInContext(script, sandbox, { filename: "live-slot-tile-hygiene.behavior.js" });
  return sandbox.__buildLiveSlotTileMarkup;
}

function loadTopologyRenderer(source) {
  const target = { innerHTML: "", querySelectorAll: () => [] };
  const sandbox = vm.createContext({ __topologyTarget: target });
  const script = [
    "const topologyContext = __topologyTarget;",
    "const state = { snapshot: { slots: [] } };",
    "function currentPlatform() { return 'truenas'; }",
    "function selectSlot() {}",
    functionSource(source, "escapeHtml"),
    functionSource(source, "sasFabricClassToken"),
    functionSource(source, "hasStoragePeerGroup"),
    functionSource(source, "sameStoragePeerGroup"),
    functionSource(source, "renderTopologyContext"),
    [
      "this.__renderTopologyContext = (slots, slot) => {",
      "  state.snapshot.slots = slots;",
      "  renderTopologyContext(slot);",
      "  return topologyContext.innerHTML;",
      "};",
    ].join("\n"),
  ].join("\n");
  vm.runInContext(script, sandbox, { filename: "topology-render-hygiene.behavior.js" });
  return sandbox.__renderTopologyContext;
}

test("live asset escapes the slot label in the live slot tile", () => {
  const buildLiveSlotTileMarkup = loadLiveSlotTileRenderer(LIVE_SOURCE);
  const html = buildLiveSlotTileMarkup({
    slot_label: '01"><img src=x onerror="boom">',
    state: "present",
    present: true,
    device_name: "sda",
    pool_name: "tank",
  });

  assert.doesNotMatch(html, /<img/);
  assert.match(html, /<span class="slot-number">01&quot;&gt;&lt;img src=x onerror=&quot;boom&quot;&gt;<\/span>/);
});

test("live asset bounds the topology pill state token", () => {
  const renderTopologyContext = loadTopologyRenderer(LIVE_SOURCE);
  const selected = {
    slot: 1,
    pool_name: "tank",
    vdev_name: "mirror-0",
    vdev_class: "data",
    device_name: "sda",
    state: "present",
    slot_label: "01",
    topology_label: "tank > mirror-0",
  };
  const peer = {
    slot: 2,
    pool_name: "tank",
    vdev_name: "mirror-0",
    vdev_class: "data",
    device_name: "sdb",
    state: 'present" data-unsafe="yes',
    slot_label: "02",
  };
  const html = renderTopologyContext([selected, peer], selected);

  assert.doesNotMatch(html, /\sdata-unsafe=/);
  assert.match(html, /class="topology-pill state-present-data-unsafe-yes"/);
});

test("live asset escapes the topology pill slot label", () => {
  const renderTopologyContext = loadTopologyRenderer(LIVE_SOURCE);
  const selected = {
    slot: 1,
    pool_name: "tank",
    vdev_name: "mirror-0",
    vdev_class: "data",
    device_name: "sda",
    state: "present",
    slot_label: "01",
    topology_label: "tank > mirror-0",
  };
  const peer = {
    slot: 2,
    pool_name: "tank",
    vdev_name: "mirror-0",
    vdev_class: "data",
    device_name: "sdb",
    state: "present",
    slot_label: '02"><img src=x onerror="boom">',
  };
  const html = renderTopologyContext([selected, peer], selected);

  assert.doesNotMatch(html, /<img/);
  assert.match(html, /<span>02&quot;&gt;&lt;img src=x onerror=&quot;boom&quot;&gt;<\/span>/);
});

test("empty bays are described as empty bays rather than disks in topology and multipath panels (#2019)", () => {
  const topologyContext = { innerHTML: "", querySelectorAll: () => [] };
  const multipathContext = { innerHTML: "" };
  const sandbox = vm.createContext({
    topologyContext,
    multipathContext,
    state: { snapshot: { slots: [] }, snapshotMode: false },
    currentPlatform: () => "core",
  });
  vm.runInContext(
    [
      "escapeHtml",
      "slotOccupancy",
      "hasStoragePeerGroup",
      "sameStoragePeerGroup",
      "renderTopologyContext",
      "renderMultipathContext",
    ].map((name) => functionSource(LIVE_SOURCE, name)).join("\n"),
    sandbox,
  );
  const emptyBay = { slot: 45, slot_label: "45", state: "empty", present: false, multipath: null };

  sandbox.renderTopologyContext(emptyBay);
  sandbox.renderMultipathContext(emptyBay);

  assert.match(topologyContext.innerHTML, /This bay is empty\./);
  assert.doesNotMatch(topologyContext.innerHTML, /This disk/);
  assert.match(multipathContext.innerHTML, /This bay is empty\./);
  assert.doesNotMatch(multipathContext.innerHTML, /This disk|Direct paths not read/);
});

test("live slot device labels isolate text in bdi so narrow bays can ellipsize the start (#2019)", () => {
  const buildLiveSlotTileMarkup = loadLiveSlotTileRenderer(LIVE_SOURCE);
  const html = buildLiveSlotTileMarkup({
    slot_label: "51",
    state: "healthy",
    present: true,
    device_name: "/dev/demo-disk-51",
    pool_name: "tank",
  });

  assert.match(html, /<span class="slot-device"><bdi>\/dev\/demo-disk-51<\/bdi><\/span>/);
});
