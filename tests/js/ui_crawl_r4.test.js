"use strict";

// Round-4 safety regressions for the UI coverage crawler (#1108, owner
// decision D-TNJ-20261108-CRAWLER-R5): #1127 storage-view heat-map SMART
// reads, and #1128 the declared follow-up window of a forced refresh. (#1119's
// Archive timestamp window lives in the restricted runner and its own tests.)
// No browser, no network.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const root = path.resolve(__dirname, "..", "..");
const req = (rel) => require(path.join(root, rel));
const ORIGIN = "http://ui.example.test";

// ------------------------------------------ #1127 storage-view SMART reads ----

const VIEW_SMART = "/api/storage-views/{view_id}/slots/{slot_index}/smart";

test("#1127 the storage-view SMART read is admitted for a storage-view target (generated reach), bound to its view, and not for an enclosure target", () => {
  const { loadInventory, readsFor, validateInventory, expandStates } = req("qa/ui-crawl/inventory");
  const inventory = loadInventory();
  assert.deepEqual(validateInventory(inventory), []);
  const states = new Map(expandStates(inventory).map((state) => [state.id, state]));
  // D-TNJ-20261109-CRAWLER-SWEEP: generated from app.js
  // (ensureStorageViewSmartSummary) for the storage-view scope kind; the
  // heat-map states no longer declare it by hand.
  const senders = ["main.heatmap", "main.heatmap.temperature", "main.heatmap.delta", "main.heatmap.metric", "main.heatmap.timeline", "main.heatmap.scale-max", "main.heatmap.select"];
  for (const id of senders) {
    const rule = readsFor(inventory, states.get(id), "storage-view").find((read) => read.path === VIEW_SMART);
    assert.ok(rule, `${id} admits ${VIEW_SMART} on a storage-view target`);
    assert.equal(rule.method, "GET");
    assert.deepEqual([...rule.query].sort(), ["enclosure_id", "storage_view_id", "system_id"]);
    assert.deepEqual(rule.bind_params, { view_id: "storage_view_id" });
    assert.equal(readsFor(inventory, states.get(id), "enclosure").some((read) => read.path === VIEW_SMART), false, `${id}: not on an enclosure target`);
  }
  // Not hand-declared on the page or any state.
  assert.equal((inventory.pages.main.reads || []).some((read) => read.path === VIEW_SMART), false);
  assert.equal(inventory.states.some((state) => (state.reads || []).some((read) => read.path === VIEW_SMART)), false);

  const { RequestGuard } = req("qa/ui-crawl/guard");
  const g = new RequestGuard({ origins: { ui: ORIGIN } });
  const url = `${ORIGIN}/api/storage-views/boot-doms/slots/0/smart?system_id=demo-system&enclosure_id=enc-1`;
  g.beginState("main.heatmap", { reads: readsFor(inventory, states.get("main.heatmap"), "storage-view"), bind: { system_id: "demo-system", storage_view_id: "boot-doms" } });
  const ok = g.admit({ method: "GET", url });
  assert.equal(ok.allowed, true, ok.reason);
  assert.equal(ok.cls, "read");
  assert.equal(g.admit({ method: "GET", url: `${ORIGIN}/api/storage-views/boot-doms/slots/0/smart?system_id=demo-system` }).allowed, true);
  // fresh=true stays an appliance load, never admitted as a read.
  const fresh = g.admit({ method: "GET", url: `${url}&fresh=true` });
  assert.equal(fresh.allowed, false);
  assert.equal(fresh.cls, "appliance-load");
  assert.equal(g.admit({ method: "GET", url: `${url}&storage_view_id=boot-doms` }).allowed, true, "the target's own view key");
  assert.equal(g.admit({ method: "GET", url: `${url}&storage_view_id=nvme-carrier-x4` }).allowed, false, "another view's key");
  assert.equal(g.admit({ method: "GET", url: `${ORIGIN}/api/storage-views/nvme-carrier-x4/slots/0/smart?system_id=demo-system` }).allowed, false, "another view in the path");
  assert.equal(g.admit({ method: "GET", url: `${url}&view=x` }).allowed, false, "an undeclared query key");
  // An enclosure target's list does not hold it.
  g.endState();
  g.beginState("main.default", { reads: readsFor(inventory, states.get("main.default"), "enclosure") });
  assert.equal(g.admit({ method: "GET", url }).allowed, false);
});

test("#1127 the CI fixture crawls a saved storage view through the real target URL, like a live view target", () => {
  const cli = req("scripts/ui_crawl.js");
  const view = cli.fixtureTargets().find((target) => /[?&]storage_view_id=/.test(target.url));
  assert.ok(view, "a fixture target selects a saved storage view");
  assert.equal(view.page, "main");
  assert.ok(view.scopeIndex > 0, "like a live view target, it runs the scope: all states");
  const ran = cli.statesFor(view, req("qa/ui-crawl/inventory").expandStates(req("qa/ui-crawl/inventory").loadInventory()), { fixture: "x", allow: [] }, {}).map((state) => state.id);
  assert.ok(ran.includes("main.heatmap") && ran.includes("main.heatmap.temperature"), ran.join(","));
  // The browser spec crawls the same target and requires the storage-view SMART read to be admitted there.
  const spec = fs.readFileSync(path.join(root, "qa/ui-coverage-primary-crawl.spec.js"), "utf8");
  assert.match(spec, /storage_view_id=boot-doms/);
  assert.match(spec, /\/api\/storage-views\/\{view_id\}\/slots\/\{slot_index\}\/smart/);
  // The fixture builder answers the view slots' SMART reads with synthetic data.
  const builder = fs.readFileSync(path.join(root, "scripts/build_ui_crawl_fixture.py"), "utf8");
  assert.match(builder, /storage_view_smart_summary_cache/);
});

// ------------------------------------------- #1128 follow-up window ----

function followState(extra = {}) {
  return {
    id: "main.refresh-now", page: "main", safety: "read", appliance_load: true, follow_up_ms: 5000,
    read_requests: [{ method: "GET", path: "/api/inventory", force: true, max: 1 }, { method: "GET", path: "/api/storage-views", force: true, max: 1 }],
    steps: [{ click: "#refresh-button" }],
    ...extra,
  };
}

test("#1128 a declared forced refresh's delayed follow-up is admitted only inside its declared follow-up window, only for its exact routes and budget", async () => {
  const { RequestGuard } = req("qa/ui-crawl/guard");
  const { runState } = req("qa/ui-crawl/actuation");
  let clock = 1000;
  const g = new RequestGuard({ origins: { ui: ORIGIN }, now: () => clock });
  const state = followState();
  g.beginState(state.id, { reads: [] });
  const sent = [];
  const driver = {
    guard: g, vars: {}, bind: { system_id: "sys-a", enclosure_id: null }, service: "ui",
    // The click sends the forced inventory read; its answer is slow, so the
    // storage-view follow-up is sent after the steps have returned.
    runSteps: async () => { sent.push(g.admit({ method: "GET", url: `${ORIGIN}/api/inventory?system_id=sys-a&force=true` })); },
  };
  const outcome = await runState(driver, state, {});
  assert.equal(outcome.status, "done");
  assert.equal(sent[0].allowed, true, sent[0].reason);
  assert.equal(g.window, null, "the state's own request window closed with its steps");
  const follow = `${ORIGIN}/api/storage-views?system_id=sys-a&force=true`;
  clock += 4000;
  const late = g.admit({ method: "GET", url: follow });
  assert.equal(late.allowed, true, late.reason);
  assert.equal(late.cls, "appliance-load");
  // Budget: the declared one storage-view read only; nothing else rides on the window.
  assert.equal(g.admit({ method: "GET", url: follow }).allowed, false, "a second follow-up");
  assert.equal(g.admit({ method: "GET", url: `${ORIGIN}/api/inventory?system_id=sys-a&force=true` }).allowed, false, "the inventory budget was spent in the state");
  assert.equal(g.admit({ method: "GET", url: `${ORIGIN}/api/sas-fabric?system_id=sys-a&force=true` }).allowed, false, "an undeclared route");
  assert.equal(g.admit({ method: "POST", url: `${ORIGIN}/api/slots/5/led?system_id=sys-a`, body: '{"action":"IDENTIFY"}' }).allowed, false, "a write");
  assert.deepEqual(g.closeFollowUp().map((entry) => entry.path), ["/api/storage-views?system_id=sys-a&force=true"]);
});

test("#1128 outside the follow-up window (expired, another target, or after the next navigation) the follow-up stays a hard failure", async () => {
  const { RequestGuard } = req("qa/ui-crawl/guard");
  const { runState } = req("qa/ui-crawl/actuation");
  const follow = (system = "sys-a") => `${ORIGIN}/api/storage-views?system_id=${system}&force=true`;
  const setup = async () => {
    const box = { clock: 0 };
    const g = new RequestGuard({ origins: { ui: ORIGIN }, now: () => box.clock });
    g.beginState("main.refresh-now", { reads: [] });
    const driver = { guard: g, vars: {}, bind: { system_id: "sys-a", enclosure_id: null }, service: "ui", runSteps: async () => {} };
    await runState(driver, followState(), {});
    return { g, box };
  };
  // Expired: 1 ms past the declared 5000 ms.
  let { g, box } = await setup();
  box.clock = 5001;
  const expired = g.admit({ method: "GET", url: follow() });
  assert.equal(expired.allowed, false);
  assert.match(expired.reason, /follow-up window/);
  // Inside the window, but another system.
  ({ g, box } = await setup());
  box.clock = 10;
  assert.equal(g.admit({ method: "GET", url: follow("sys-b") }).allowed, false);
  // Closed by the next navigation (the crawler closes it when the next page load starts).
  ({ g, box } = await setup());
  g.closeFollowUp();
  assert.equal(g.admit({ method: "GET", url: follow() }).allowed, false);
  // A state that declares no follow-up window gets none.
  const g2 = new RequestGuard({ origins: { ui: ORIGIN }, now: () => 0 });
  g2.beginState("main.refresh-now", { reads: [] });
  await runState({ guard: g2, vars: {}, bind: { system_id: "sys-a", enclosure_id: null }, service: "ui", runSteps: async () => {} }, followState({ follow_up_ms: undefined }), {});
  assert.equal(g2.admit({ method: "GET", url: follow() }).allowed, false);
});

test("#1128 the follow-up window is declared, short and only on forced-refresh read states; the crawler closes it at the next navigation", async () => {
  const { loadInventory, validateInventory, MAX_FOLLOW_UP_MS } = req("qa/ui-crawl/inventory");
  const inventory = loadInventory();
  const refresh = inventory.states.find((state) => state.id === "main.refresh-now");
  assert.ok(Number.isInteger(refresh.follow_up_ms) && refresh.follow_up_ms > 0 && refresh.follow_up_ms <= MAX_FOLLOW_UP_MS, String(refresh.follow_up_ms));
  assert.ok(MAX_FOLLOW_UP_MS <= 60_000, "short");
  const variant = (patch) => {
    const copy = JSON.parse(JSON.stringify(inventory));
    Object.assign(copy.states.find((state) => state.id === "main.refresh-now"), patch);
    return validateInventory(copy).join("\n");
  };
  assert.match(variant({ follow_up_ms: MAX_FOLLOW_UP_MS + 1 }), /follow_up_ms/);
  assert.match(variant({ follow_up_ms: 0 }), /follow_up_ms/);
  assert.match(variant({ follow_up_ms: "30000" }), /follow_up_ms/);
  assert.match(variant({ read_requests: [{ method: "POST", path: "/api/export/enclosure-snapshot" }], appliance_load: false }), /follow_up_ms/);
  const copy = JSON.parse(JSON.stringify(inventory));
  copy.states.find((state) => state.id === "main.default").follow_up_ms = 1000;
  assert.match(validateInventory(copy).join("\n"), /main\.default.*follow_up_ms/);

  // The crawler ends a follow-up window when the next page load starts.
  const { Crawler } = req("qa/ui-crawl/crawler");
  const { RequestGuard } = req("qa/ui-crawl/guard");
  const g = new RequestGuard({ origins: { ui: ORIGIN }, now: () => 0 });
  g.openFollowUp("main.refresh-now", [{ method: "GET", path: "/api/storage-views", force: true, max: 1 }], { bind: { system_id: "sys-a" }, ms: 5000 });
  assert.equal(g.admit({ method: "GET", url: `${ORIGIN}/api/storage-views?system_id=sys-a&force=true` }).allowed, true);
  const crawler = Object.create(Crawler.prototype);
  Object.assign(crawler, { guard: g, inventory, fixtureMode: false, writeSystem: null });
  await crawler.withLoadWindow({ page: "main", label: "t", url: `${ORIGIN}/?system_id=sys-a`, system: "sys-a", platform: "core" }, async () => {
    assert.equal(g.followUp, null, "closed before the next navigation");
  });
  assert.equal(crawler.followUpAdmitted.length, 1);
  assert.equal(crawler.followUpAdmitted[0].state, "main.refresh-now");
});
