"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/app.js"), "utf8");
const TEMPLATE = fs.readFileSync(path.join(ROOT, "app/templates/index.html"), "utf8");
const { SKIP_REASON, currentSourceDemo } = require("./current_source_demo");

// A current-source demo build (PUBLIC_DEMO_ARTIFACT), never the checked-in
// public-demo/index.html, which is only rebuilt when a release is cut.
const PUBLIC_DEMO = currentSourceDemo();
const DEMO_SKIP = PUBLIC_DEMO === null && SKIP_REASON;

test("the read UI accepts a preloaded Storage Fabric payload in snapshot mode only", () => {
  assert.match(
    TEMPLATE,
    /preloadedSasFabric: \{\{ preloaded_sas_fabric_json \| default\("null"\) \| script_json_text \}\},/,
    "the bootstrap must carry the payload through the hardened script_json filter"
  );
  assert.match(
    APP_SOURCE,
    /const preloadedSasFabric = snapshotMode \? \(bootstrap\.preloadedSasFabric \|\| null\) : null;/,
    "a live page must ignore any preloaded payload and fetch its own"
  );
  assert.match(APP_SOURCE, /data: preloadedSasFabric,/, "snapshot mode seeds state.sasFabric.data");
});

test("the generated public demo embeds a frozen fabric payload that lights the bay grid", { skip: DEMO_SKIP }, () => {
  const marker = "preloadedSasFabric: ";
  const start = PUBLIC_DEMO.indexOf(marker);
  assert.notEqual(start, -1, "the artifact must carry a preloadedSasFabric bootstrap entry");
  const end = PUBLIC_DEMO.indexOf("\n", start);
  const raw = PUBLIC_DEMO.slice(start + marker.length, end).replace(/,$/, "");
  const payload = JSON.parse(raw);

  assert.equal(payload.available, true);
  assert.equal(payload.platform, "core");
  assert.equal(payload.controllers.length, 2);
  assert.equal(payload.paths.length, 3);
  assert.ok(
    payload.paths.some((entry) => entry.state === "passive"),
    "a standby path remains passive in the exported map"
  );
  assert.ok(payload.paths.every((entry) => ["active", "passive"].includes(entry.state)), "no invented failure");
  assert.equal(payload.expanders.length, 0, "no expander or cable is invented");
  assert.deepEqual(payload.raw.controller_read.counts, { expanders: "not_read", enclosures: "not_read" });
  assert.deepEqual(payload.enclosures, [], "no SES or expander hop is invented");

  const laneSlots = new Map();
  for (const entry of payload.paths) {
    const seen = laneSlots.get(entry.controller) || new Set();
    entry.slots.forEach((slotNumber) => seen.add(slotNumber));
    laneSlots.set(entry.controller, seen);
  }
  assert.equal(laneSlots.size, 2, "two controller presentations");
  for (const [controller, slots] of laneSlots) {
    assert.ok(slots.size > 0 && slots.size < 60, `${controller} must light some bays and dim others`);
  }

  // Bays the fixture reports as empty and that fall outside a lane become the
  // empty placeholders; populated bays outside a lane become the dim ones.
  const laneOne = laneSlots.get("demo-hba-0");
  assert.equal(laneOne.has(45), false, "bay 45 is empty and outside lane one");
  assert.equal(laneOne.has(57), true, "bay 57 has a path on each controller");
  assert.deepEqual(laneOne, laneSlots.get("demo-hba-1"));
  assert.equal(laneOne.size, 45);

  // Each controller's observation stays on the bay's own trace (path_states
  // below); a bay trace naming no bay node would be reported as not drawn.
  const bayNodes = new Set(payload.nodes.filter((node) => node.kind === "bay").map((node) => node.id));
  assert.deepEqual(payload.traces.filter((trace) => trace.kind === "bay" && !bayNodes.has(trace.id)), []);
  const bay = payload.traces.find(trace => trace.id === "bay:57");
  assert.ok(bay, "clicking a bay looks up its unqualified trace ID");
  assert.deepEqual(bay.slots, [57]);
  assert.deepEqual(bay.node_ids.filter(id => id.startsWith("controller:")), ["controller:demo-hba-0", "controller:demo-hba-1"]);
  assert.deepEqual(bay.metrics.path_states.map(row => [row.controller, row.state]),
    [["demo-hba-0", "passive"], ["demo-hba-1", "active"]]);
});

test("the generated demo ships the layout-shaped grid renderer", { skip: DEMO_SKIP }, () => {
  for (const token of [
    "sas-fabric-bay-layout",
    "sas-fabric-bay-row",
    "sas-fabric-bay-group",
    "sas-fabric-bay-edge-label",
    "buildLayoutGridRows",
  ]) {
    assert.ok(PUBLIC_DEMO.includes(token), `${token} must be present in the generated demo`);
  }
});
