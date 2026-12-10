"use strict";

// Round-4 safety regressions for the UI coverage crawler (#1108, owner
// decision D-TNJ-20261108-CRAWLER-R5): #1117 monotonic identify lease and
// watchdog liveness supervision, #1127 storage-view heat-map SMART reads, and
// #1128 the declared follow-up window of a forced refresh. (#1119's Archive
// timestamp window lives in the restricted runner and its own tests.) No
// browser, no network beyond 127.0.0.1.

const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");

const root = path.resolve(__dirname, "..", "..");
const req = (rel) => require(path.join(root, rel));
const ORIGIN = "http://ui.example.test";
const CLOCK_SHIFT = path.join(root, "tests/js/fixtures/ui_crawl_clock_shift.js");

function tmpDir(label) {
  return fs.mkdtempSync(path.join(process.env.TMPDIR || os.tmpdir(), `uic4-${label}-`));
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Whatever a failing test leaves behind (servers, children, watchdogs) is
// closed at the end, so a red run reports instead of hanging.
const leftovers = [];
test.after(() => {
  for (const close of leftovers) {
    try {
      close();
    } catch {
      // already gone
    }
  }
});

function waitFor(predicate, message, ms = 15_000) {
  const deadline = Date.now() + ms;
  return new Promise((resolve, reject) => {
    const timer = setInterval(() => {
      if (predicate()) {
        clearInterval(timer);
        resolve();
      } else if (Date.now() > deadline) {
        clearInterval(timer);
        reject(new Error(message()));
      }
    }, 10);
  });
}

function pidAlive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return error.code === "EPERM";
  }
}

function fakeAppliance({ holdIdentify = null } = {}) {
  const seen = [];
  const lit = new Set();
  const server = http.createServer((request, response) => {
    let body = "";
    request.on("data", (chunk) => { body += chunk; });
    request.on("end", async () => {
      const url = new URL(request.url, "http://127.0.0.1");
      seen.push({ at: performance.now(), line: `${request.method} ${url.pathname}${url.search} ${body}` });
      const led = /^\/api\/slots\/(\d+)\/led$/.exec(url.pathname);
      response.setHeader("Content-Type", "application/json");
      if (led && request.method === "POST") {
        const payload = JSON.parse(body || "{}");
        const action = payload.action;
        const leaseBootEpoch = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
        if (action === "ISSUE") {
          return response.end(JSON.stringify({
            ok: true,
            lease_issued: true,
            slot: Number(led[1]),
            requested_active: false,
            lease_generation: payload.lease_generation,
            lease_boot_epoch: leaseBootEpoch,
          }));
        }
        if (action === "IDENTIFY" && holdIdentify) await holdIdentify;
        if (action === "IDENTIFY") lit.add(led[1]);
        else lit.delete(led[1]);
        return response.end(JSON.stringify({
          ok: true,
          slot: Number(led[1]),
          identify_active: action === "IDENTIFY",
          requested_active: action === "IDENTIFY",
          lease_generation: payload.lease_generation,
          lease_boot_epoch: leaseBootEpoch,
        }));
      }
      if (url.pathname === "/api/inventory") {
        return response.end(JSON.stringify({ slots: [5, 6].map((slot) => ({ slot, state: "healthy", identify_active: lit.has(String(slot)) })) }));
      }
      response.statusCode = 404;
      return response.end("{}");
    });
  });
  leftovers.push(() => { server.closeAllConnections(); server.close(); });
  return new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve({ server, seen, lit, origin: `http://127.0.0.1:${server.address().port}` })));
}

function startChild(appliance, dir, args = [], env = {}) {
  const ledger = path.join(dir, "led-ledger.json");
  const child = spawn(process.execPath, [path.join(root, "tests/js/fixtures/ui_crawl_led_child.js"), appliance.origin, ledger, dir, ...args], {
    stdio: ["ignore", "pipe", "pipe"], env: { ...process.env, ...env },
  });
  const state = { out: "", child, ledger, code: undefined };
  child.stdout.on("data", (chunk) => { state.out += chunk; });
  child.stderr.on("data", (chunk) => { state.out += chunk; });
  leftovers.push(() => {
    const watchdog = /WATCHDOG (\d+)/.exec(state.out);
    if (watchdog) process.kill(Number(watchdog[1]), "SIGKILL");
  });
  leftovers.push(() => child.kill("SIGKILL"));
  state.exited = new Promise((resolve) => child.on("exit", (code, signal) => { state.code = code ?? signal; resolve(state.code); }));
  return state;
}

// The wall-clock fields of every lease move one hour ahead: what an ISO
// deadline looks like after the wall clock stepped back (DayBreak #1117).
function shiftLeaseWallFields(file, ms) {
  const doc = JSON.parse(fs.readFileSync(file, "utf8"));
  doc.armed = doc.armed.map((entry) => ({
    ...entry,
    armedAt: new Date(Date.parse(entry.armedAt) + ms).toISOString(),
    expiresAt: new Date(Date.parse(entry.expiresAt) + ms).toISOString(),
  }));
  fs.writeFileSync(file, JSON.stringify(doc));
}

const CLEAR_LINE = /^POST \/api\/slots\/5\/led\?system_id=sys-a&enclosure_id=enc-1 \{"action":"CLEAR","lease_generation":"[^"]+"(?:,"lease_boot_epoch":"[^"]+")?\}/;

test("#1131 killing the crawler before the reply leaves its watchdog covering a late identify", async () => {
  const held = Promise.withResolvers();
  const appliance = await fakeAppliance({ holdIdentify: held.promise });
  const run = startChild(appliance, tmpDir("late"));
  try {
    await waitFor(() => appliance.seen.some(({ line }) => line.includes('"IDENTIFY"')), () => "identify never arrived");
    run.child.kill("SIGKILL");
    await run.exited;
    await waitFor(() => appliance.seen.filter(({ line }) => line.startsWith("GET /api/inventory")).length >= 2, () => "no post-settle watchdog read");
    const before = appliance.seen.length;
    held.resolve();
    await waitFor(() => appliance.seen.slice(before).some(({ line }) => CLEAR_LINE.test(line)) || !JSON.parse(fs.readFileSync(run.ledger)).armed.length,
      () => "watchdog did not reconcile the late identify");
    assert.equal(JSON.parse(fs.readFileSync(run.ledger)).armed.length, 1, "a dead client cannot acknowledge its request");
    assert.equal(appliance.lit.has("5"), false, "watchdog cleared the delayed effect");
  } finally {
    held.resolve();
  }
});

test("#1583 a dead owner's unresolved lease ends the watchdog with a hold", async (t) => {
  const appliance = await fakeAppliance();
  const dir = tmpDir("orphan");
  const file = path.join(dir, "ledger");
  const owner = 2147483647;
  const { LedLedger, armedEntry } = req("qa/ui-crawl/ledger");
  const ledger = new LedLedger(file);
  ledger.write([{ ...armedEntry(`${appliance.origin}/api/slots/5/led`, "led"), ownerPid: owner, requestId: "lost", pending: true }]);
  appliance.lit.add("5");
  const child = spawn(process.execPath, [path.join(root, "qa/ui-crawl/led-watchdog.js"), "--ledger", file, "--owner", String(owner), "--out", dir,
    "--poll-ms", "20", "--settle-ms", "20", "--recheck-ms", "20", "--max-life-ms", "200"], { timeout: 3000 });
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const code = await new Promise((resolve) => child.once("exit", resolve));
  assert.equal(code, 3, "must exit on its own with cleanup uncertain");
  const receipt = JSON.parse(fs.readFileSync(path.join(dir, "led-watchdog.json")));
  assert.equal(receipt.ok, false);
  assert.equal(receipt.remaining, 1);
  assert.deepEqual(ledger.entries().map((e) => [e.requestId, e.pending]), [["lost", true]]);
  assert.equal(appliance.lit.has("5"), false);
});

test("watchdog clears and verifies the bay when the armed ledger can no longer be written", async (t) => {
  const appliance = await fakeAppliance();
  const dir = tmpDir("claim-write");
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const { LedLedger, armedEntry } = req("qa/ui-crawl/ledger");
  const ledger = new LedLedger(path.join(dir, "ledger"));
  const owner = 2147483647; // Dead owner: run a single recovery tick, retaining the pending lease.
  const entry = armedEntry(`${appliance.origin}/api/slots/5/led?system_id=sys-a&enclosure_id=enc-1`, "led");
  ledger.write([{ ...entry, ownerPid: owner, generation: "gen-5", requestId: "req-5", pending: true }]);
  appliance.lit.add("5");
  t.mock.method(LedLedger.prototype, "write", () => { throw new Error("disk full"); });
  const { run } = req("qa/ui-crawl/led-watchdog");
  assert.equal(await run({ ledger: ledger.file, owner, out: dir, pollMs: 50, maxLifeMs: 0, verifyMs: 500, requestMs: 500 }), 3);
  assert.equal(appliance.seen.filter(({ line }) => CLEAR_LINE.test(line)).length, 1);
  assert.equal(appliance.lit.has("5"), false);
  const receipt = JSON.parse(fs.readFileSync(path.join(dir, "led-watchdog.json")));
  assert.equal(receipt.cleared[0].verified, true);
});

// ------------------------------------------------ #1117 monotonic lease ----

test("#1117 lease expiry follows the monotonic clock; wall-clock fields can only shorten it", () => {
  const { leaseExpired, monoNow, bootId, MAX_LEASE_MS } = req("qa/ui-crawl/ledger");
  const now = monoNow();
  const hour = 3_600_000;
  const fresh = { armedMono: now - 100, leaseMs: 1500, bootId: bootId(), armedAt: new Date().toISOString(), expiresAt: new Date(Date.now() + 1400).toISOString() };
  assert.equal(leaseExpired(fresh), false);
  // A backward wall-clock step (or an edited ISO deadline) cannot extend it.
  const stepped = { ...fresh, armedMono: now - 1600, armedAt: new Date(Date.now() + hour).toISOString(), expiresAt: new Date(Date.now() + 2 * hour).toISOString() };
  assert.equal(leaseExpired(stepped), true);
  assert.equal(leaseExpired(stepped, { wall: Date.now() - hour }), true);
  // A lease longer than the cap is held to the cap.
  assert.equal(leaseExpired({ ...fresh, armedMono: now - MAX_LEASE_MS - 1, leaseMs: 10 * MAX_LEASE_MS }), true);
  // A forward wall step only ends it early (clearing early is safe).
  assert.equal(leaseExpired({ ...fresh, armedAt: new Date(Date.now() - 60_000).toISOString() }), true);
  // No monotonic stamp, another boot, or a stamp from the future: expired (clear it).
  assert.equal(leaseExpired({ ...fresh, armedMono: undefined }), true);
  assert.equal(leaseExpired({ ...fresh, bootId: "another-boot" }), true);
  assert.equal(leaseExpired({ ...fresh, armedMono: now + 60_000 }), true);
});

test("#1117 the watchdog counts as alive only with a fresh monotonic heartbeat from this boot, and IDENTIFY also needs the in-process supervisor", () => {
  const { LedLedger, armedEntry, monoNow, bootId, writeDurable } = req("qa/ui-crawl/ledger");
  const dir = tmpDir("beat");
  const ledger = new LedLedger(path.join(dir, "ledger.json"), { leaseMs: 1500 });
  const beat = (fields) => writeDurable(ledger.watchdogFile, JSON.stringify({ pid: process.pid, ownerPid: process.pid, bootId: bootId(), heartbeatMono: monoNow(), heartbeatAt: new Date().toISOString(), ...fields }));
  beat({});
  assert.equal(ledger.watchdogAlive(), true);
  // The wall-clock stamp says nothing: a backward step makes an old beat look new.
  beat({ heartbeatMono: monoNow() - 10_000, heartbeatAt: new Date(Date.now() + 3_600_000).toISOString() });
  assert.equal(ledger.watchdogAlive(), false, "a stale monotonic heartbeat is not alive");
  beat({ heartbeatAt: new Date(Date.now() - 3_600_000).toISOString() });
  assert.equal(ledger.watchdogAlive(), true, "a fresh monotonic heartbeat is alive whatever the wall clock says");
  beat({ heartbeatMono: monoNow() + 60_000 });
  assert.equal(ledger.watchdogAlive(), false, "a heartbeat from the future is not evidence");
  beat({ bootId: "another-boot" });
  assert.equal(ledger.watchdogAlive(), false);
  beat({ heartbeatMono: undefined });
  assert.equal(ledger.watchdogAlive(), false, "a heartbeat without a monotonic stamp is not evidence");
  // A live watchdog is not enough: the crawler's own supervisor must be running.
  beat({});
  const entry = armedEntry(`${ORIGIN}/api/slots/5/led?system_id=a&enclosure_id=e`, "main.led");
  assert.throws(() => ledger.arm(entry), /supervisor/);
  ledger.supervisor = { alive: () => false };
  assert.throws(() => ledger.arm(entry), /supervisor/);
  ledger.supervisor = { alive: () => true };
  const lease = ledger.arm(entry);
  assert.equal(typeof lease.armedMono, "number");
  assert.equal(lease.bootId, bootId());
  assert.equal(lease.leaseMs, 1500);
});

test("#1117 a watchdog that dies while the crawler is stuck and the wall clock steps back: the crawler's supervisor turns the exact bay off within the cap, then the crawl fails", async () => {
  const appliance = await fakeAppliance();
  const dir = tmpDir("wdkill");
  const flag = path.join(dir, "clock-back");
  const run = startChild(appliance, dir, ["block", "6000"], { NODE_OPTIONS: `--require ${CLOCK_SHIFT}`, UI_CRAWL_TEST_CLOCK_FLAG: flag });
  await waitFor(() => run.out.includes("ARMED"), () => `child never armed: ${run.out}`);
  const armedAt = performance.now();
  const watchdogPid = Number(/WATCHDOG (\d+)/.exec(run.out)[1]);
  assert.equal(appliance.lit.has("5"), true);
  // The wall clock steps back an hour (crawler and watchdog) and the lease's ISO deadline now reads an hour ahead.
  fs.writeFileSync(flag, "");
  shiftLeaseWallFields(run.ledger, 3_600_000);
  await sleep(150); // the crawler's main thread is blocked by now
  process.kill(watchdogPid, "SIGKILL");
  // Lease 1500 ms: off within the cap plus one supervisor tick and its grace.
  await waitFor(() => !appliance.lit.has("5"), () => `still lit: ${run.out}\n${appliance.seen.map((s) => s.line).join("\n")}`, 4000);
  const offAfter = performance.now() - armedAt;
  assert.ok(offAfter < 1500 + 1000, `off ${Math.round(offAfter)} ms after IDENTIFY`);
  assert.equal(pidAlive(run.child.pid), true, "the crawler is still alive");
  assert.equal(run.out.includes("UNBLOCKED"), false, "the crawler's main thread was still stuck when the light went off");
  assert.ok(appliance.seen.some((s) => CLEAR_LINE.test(s.line)), "the exact system/enclosure/bay was cleared");
  // Once it can run again, the crawler fails (it does not carry on without a watchdog).
  const code = await run.exited;
  assert.equal(code, 2, run.out);
  assert.match(run.out, /LOST .*watchdog/);
  assert.equal(appliance.lit.has("5"), false);
  assert.deepEqual(JSON.parse(fs.readFileSync(run.ledger, "utf8")).armed, []);
  appliance.server.close();
});

test("#1117 with crawler and watchdog alive, a backward wall-clock step and an hour-ahead ISO deadline do not extend identify past the cap", async () => {
  const appliance = await fakeAppliance();
  const dir = tmpDir("clock");
  const flag = path.join(dir, "clock-back");
  const run = startChild(appliance, dir, ["hang"], { NODE_OPTIONS: `--require ${CLOCK_SHIFT}`, UI_CRAWL_TEST_CLOCK_FLAG: flag });
  await waitFor(() => run.out.includes("ARMED"), () => `child never armed: ${run.out}`);
  const armedAt = performance.now();
  fs.writeFileSync(flag, "");
  shiftLeaseWallFields(run.ledger, 3_600_000);
  await waitFor(() => !appliance.lit.has("5"), () => `lease did not cap identify: ${run.out}`, 4000);
  assert.ok(performance.now() - armedAt < 1500 + 1000);
  assert.equal(pidAlive(run.child.pid), true, "the crawler is still alive");
  const watchdogPid = Number(/WATCHDOG (\d+)/.exec(run.out)[1]);
  assert.equal(pidAlive(watchdogPid), true, "the watchdog is still alive");
  // The watchdog heartbeats with monotonic stamps from this boot.
  const beat = JSON.parse(fs.readFileSync(`${run.ledger}.watchdog`, "utf8"));
  assert.equal(typeof beat.heartbeatMono, "number");
  assert.equal(beat.bootId, req("qa/ui-crawl/ledger").bootId());
  await waitFor(() => fs.existsSync(path.join(dir, "led-watchdog.json")), () => "no watchdog receipt", 3000);
  const receipt = JSON.parse(fs.readFileSync(path.join(dir, "led-watchdog.json"), "utf8"));
  assert.ok(receipt.cleared.some((item) => item.reason === "lease-expired" && item.verified), JSON.stringify(receipt));
  run.child.kill("SIGTERM");
  await run.exited;
  appliance.server.close();
});

test("#1117 with the watchdog heartbeating but not clearing, the supervisor clears a lease that outlived its cap and the crawl fails; a lease the watchdog is clearing is left to it", async () => {
  const appliance = await fakeAppliance();
  const { LedLedger, armedEntry, monoNow, bootId, writeDurable } = req("qa/ui-crawl/ledger");
  const { startLedSupervisor } = req("qa/ui-crawl/led-supervisor");
  const dir = tmpDir("overrun");
  const ledger = new LedLedger(path.join(dir, "ledger.json"), { leaseMs: 500 });
  // A heartbeating "watchdog" (this process) that never clears anything.
  const beat = () => writeDurable(ledger.watchdogFile, JSON.stringify({ pid: process.pid, ownerPid: process.pid, bootId: bootId(), heartbeatMono: monoNow(), heartbeatAt: new Date().toISOString() }));
  beat();
  const beating = setInterval(beat, 100);
  const events = [];
  const supervisor = await startLedSupervisor({ ledger, intervalMs: 50, graceMs: 200, verifyMs: 1000, onLost: (event) => events.push(event) });
  try {
    // Bay 6 is being cleared by the watchdog (slowly): not an overrun.
    const six = ledger.arm(armedEntry(`${appliance.origin}/api/slots/6/led?system_id=sys-a&enclosure_id=enc-1`, "main.led"));
    ledger.update({ origin: six.origin, path: six.path, system_id: six.system_id, enclosure_id: six.enclosure_id }, {
      clearingOwner: "watchdog", clearingMono: monoNow(), clearingStartedMono: monoNow(), clearingBootId: bootId(), clearingRequestId: six.requestId,
    });
    appliance.lit.add("6");
    ledger.arm(armedEntry(`${appliance.origin}/api/slots/5/led?system_id=sys-a&enclosure_id=enc-1`, "main.led"));
    appliance.lit.add("5");
    const armedAt = performance.now();
    await waitFor(() => !appliance.lit.has("5"), () => `overrun not cleared: ${JSON.stringify(events)}`, 3000);
    assert.ok(performance.now() - armedAt >= 500, "not before the cap");
    await waitFor(() => events.length > 0, () => "no event", 2000);
    assert.equal(events[0].type, "lease-overrun");
    assert.ok(appliance.seen.some((s) => CLEAR_LINE.test(s.line)));
    assert.equal(appliance.lit.has("6"), true, "the lease the watchdog is clearing was left to it");
  } finally {
    clearInterval(beating);
    await supervisor.stop();
    appliance.server.close();
  }
});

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

// ----------------------------------------- #1702 overrun recovery ----

test("#1702 watchdogClearingActive, watchdogRecheckFresh, and leaseOverrunEligible enforce bounds and boot identity", () => {
  const { watchdogClearingActive, watchdogClearedFor, watchdogRecheckFresh, leaseOverrunEligible } = req("qa/ui-crawl/led-supervisor");
  const boot = "boot-a";
  const nowMono = 100_000;
  const nowWall = Date.parse("2026-12-04T12:00:00.000Z");
  assert.equal(watchdogClearedFor({ requestId: "req-1", watchdogClearedAt: new Date(nowWall).toISOString(), watchdogClearedRequestId: "req-1" }), true);
  assert.equal(watchdogClearedFor({ requestId: "req-2", watchdogClearedAt: new Date(nowWall).toISOString(), watchdogClearedRequestId: "req-1" }), false);

  const clearedFresh = {
    requestId: "req-1",
    bootId: boot,
    watchdogClearedAt: new Date(nowWall - 3000).toISOString(),
    watchdogClearedMono: nowMono - 3000,
    watchdogClearedBootId: boot,
    watchdogClearedRequestId: "req-1",
    watchdogRecheckedAt: new Date(nowWall - 400).toISOString(),
    watchdogRecheckedMono: nowMono - 400,
    watchdogRecheckedBootId: boot,
    watchdogRecheckedRequestId: "req-1",
  };
  assert.equal(watchdogRecheckFresh(clearedFresh, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, currentBootId: boot }), true);
  assert.equal(watchdogRecheckFresh({ ...clearedFresh, watchdogRecheckedMono: nowMono - 2000 }, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, currentBootId: boot }), false, "stale post-clear recheck stops suppressing readback");
  assert.equal(watchdogRecheckFresh({ ...clearedFresh, watchdogRecheckedBootId: "boot-b" }, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, currentBootId: boot }), false, "different boot recheck is stale");
  assert.equal(watchdogRecheckFresh({ ...clearedFresh, watchdogRecheckedRequestId: "req-old" }, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, currentBootId: boot }), false, "mismatched recheck requestId is stale");
  assert.equal(watchdogRecheckFresh({ requestId: "req-1", watchdogClearedAt: new Date(nowWall - 500).toISOString(), watchdogClearedRequestId: "req-1" }, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, currentBootId: boot }), true, "wall fallback accepts recent clear");
  assert.equal(watchdogRecheckFresh({ requestId: "req-1", watchdogClearedAt: new Date(nowWall - 2500).toISOString(), watchdogClearedRequestId: "req-1" }, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, currentBootId: boot }), false, "wall fallback expires");

  // leaseOverrunEligible must never subtract an old boot's armedMono from the new boot's clock.
  const sameBootLease = { bootId: boot, armedMono: nowMono - 1000, armedAt: new Date(nowWall - 1000).toISOString(), leaseMs: 1000 };
  assert.equal(leaseOverrunEligible({ ...sameBootLease, armedMono: nowMono - 500, armedAt: new Date(nowWall - 500).toISOString() }, { mono: nowMono, wall: nowWall, graceMs: 300, currentBootId: boot }), false, "unexpired same-boot lease is not eligible");
  assert.equal(leaseOverrunEligible(sameBootLease, { mono: nowMono, wall: nowWall, graceMs: 300, currentBootId: boot }), false, "expired same-boot lease waits for graceMs");
  assert.equal(leaseOverrunEligible({ ...sameBootLease, armedMono: nowMono - 1300, armedAt: new Date(nowWall - 1300).toISOString() }, { mono: nowMono, wall: nowWall, graceMs: 300, currentBootId: boot }), true, "expired same-boot lease past graceMs is eligible");
  const priorBootLease = { bootId: "boot-old", armedMono: nowMono + 9_000_000, armedAt: new Date(nowWall - 100).toISOString(), leaseMs: 20_000 };
  assert.equal(leaseOverrunEligible(priorBootLease, { mono: nowMono, wall: nowWall, graceMs: 3000, currentBootId: boot }), true, "boot-ID mismatch is immediately eligible without subtracting old armedMono");
  const futureMonoLease = { bootId: boot, armedMono: nowMono + 5000, armedAt: new Date(nowWall - 100).toISOString(), leaseMs: 20_000 };
  assert.equal(leaseOverrunEligible(futureMonoLease, { mono: nowMono, wall: nowWall, graceMs: 3000, currentBootId: boot }), true, "negative monotonic age is immediately eligible");

  // Unified clearing ownership claims (activeClearingOwner) and watchdogProgressedSince.
  const { activeClearingOwner } = req("qa/ui-crawl/ledger");
  const { watchdogProgressedSince } = req("qa/ui-crawl/led-supervisor");
  const supClaim = {
    requestId: "req-1",
    bootId: boot,
    clearingOwner: "supervisor",
    clearingAt: new Date(nowWall - 200).toISOString(),
    clearingMono: nowMono - 200,
    clearingStartedMono: nowMono - 600,
    clearingBootId: boot,
    clearingRequestId: "req-1",
  };
  assert.equal(activeClearingOwner(supClaim, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, maxSpanMs: 5000, currentBootId: boot }), "supervisor");
  assert.equal(watchdogClearingActive(supClaim, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, maxSpanMs: 5000, currentBootId: boot }), false);
  assert.equal(activeClearingOwner({ ...supClaim, clearingOwner: "watchdog" }, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, maxSpanMs: 5000, currentBootId: boot }), "watchdog");
  assert.equal(watchdogClearingActive({ ...supClaim, clearingOwner: "watchdog" }, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, maxSpanMs: 5000, currentBootId: boot }), true);
  assert.equal(activeClearingOwner({ ...supClaim, clearingMono: nowMono - 2000 }, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, maxSpanMs: 5000, currentBootId: boot }), null, "aged clearingMono is stale");
  assert.equal(activeClearingOwner({ ...supClaim, clearingStartedMono: nowMono - 5000 }, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, maxSpanMs: 5000, currentBootId: boot }), null, "clearingStartedMono span cap enforced");
  assert.equal(activeClearingOwner({ ...supClaim, clearingBootId: "boot-b" }, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, maxSpanMs: 5000, currentBootId: boot }), null, "different boot claim rejected");
  assert.equal(activeClearingOwner({ ...supClaim, clearingRequestId: "req-old" }, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, maxSpanMs: 5000, currentBootId: boot }), null, "mismatched requestId claim rejected");
  assert.equal(activeClearingOwner({ ...supClaim, clearingRequestId: null }, { mono: nowMono, wall: nowWall, maxAgeMs: 2000, maxSpanMs: 5000, currentBootId: boot }), null, "missing requestId on unified claim rejected");

  assert.equal(watchdogProgressedSince(clearedFresh, { sinceMono: nowMono - 500, currentBootId: boot }), true, "newer watchdogRecheckedMono counts as progress");
  assert.equal(watchdogProgressedSince(clearedFresh, { sinceMono: nowMono - 200, currentBootId: boot }), false, "older watchdogRecheckedMono does not count as progress");
  assert.equal(watchdogProgressedSince({ ...clearedFresh, watchdogRecheckedMono: null, watchdogClearedMono: nowMono - 300 }, { sinceMono: nowMono - 500, currentBootId: boot }), true, "newer watchdogClearedMono counts as progress");
  assert.equal(watchdogProgressedSince(clearedFresh, { sinceMono: nowMono - 500, currentBootId: "boot-b" }), false, "other boot progress ignored");
  assert.equal(watchdogProgressedSince({ ...clearedFresh, watchdogClearedRequestId: "req-old", watchdogRecheckedRequestId: "req-old" }, { sinceMono: nowMono - 500, currentBootId: boot }), false, "mismatched requestId progress ignored");
});

test("#1702 supervisor retries overrun clear after failure and re-checks late IDENTIFY", async () => {
  let failClearCount = 3; // Fails all 3 attempts of the first clearAndVerify call.
  const seen = [];
  const lit = new Set(["5"]);
  const server = http.createServer((request, response) => {
    let body = "";
    request.on("data", (chunk) => { body += chunk; });
    request.on("end", () => {
      const url = new URL(request.url, "http://127.0.0.1");
      seen.push(`${request.method} ${url.pathname}${url.search} ${body}`);
      response.setHeader("Content-Type", "application/json");
      const led = /^\/api\/slots\/(\d+)\/led$/.exec(url.pathname);
      if (led && request.method === "POST") {
        const payload = JSON.parse(body || "{}");
        if (payload.action === "CLEAR" && failClearCount > 0) {
          failClearCount -= 1;
          response.statusCode = 503;
          return response.end(JSON.stringify({ ok: false, detail: "transient error" }));
        }
        if (payload.action === "CLEAR") lit.delete(led[1]);
        return response.end(JSON.stringify({
          ok: true, slot: Number(led[1]), identify_active: false, requested_active: false, lease_generation: payload.lease_generation,
        }));
      }
      if (url.pathname === "/api/inventory") {
        return response.end(JSON.stringify({ slots: [{ slot: 5, state: "healthy", identify_active: lit.has("5") }] }));
      }
      response.statusCode = 404;
      return response.end("{}");
    });
  });
  leftovers.push(() => { server.closeAllConnections(); server.close(); });
  const origin = await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(`http://127.0.0.1:${server.address().port}`)));

  const { LedLedger, armedEntry, monoNow, bootId, writeDurable } = req("qa/ui-crawl/ledger");
  const { startLedSupervisor } = req("qa/ui-crawl/led-supervisor");
  const dir = tmpDir("overrun-retry");
  const ledger = new LedLedger(path.join(dir, "ledger.json"), { leaseMs: 500 });
  const beat = () => writeDurable(ledger.watchdogFile, JSON.stringify({ pid: process.pid, ownerPid: process.pid, bootId: bootId(), heartbeatMono: monoNow(), heartbeatAt: new Date().toISOString() }));
  beat();
  const beating = setInterval(beat, 100);
  const supervisor = await startLedSupervisor({ ledger, intervalMs: 50, graceMs: 100, verifyMs: 500, clearingTimeoutMs: 500 });
  try {
    const lease = ledger.arm(armedEntry(`${origin}/api/slots/5/led?system_id=sys-a&enclosure_id=enc-1`, "main.led"));
    // First clearAndVerify fails all 3 attempts, then the retry on the next tick succeeds.
    await waitFor(
      () => !lit.has("5") && supervisor.events.some((ev) => ev.type === "lease-overrun" && ev.results?.[0]?.verified === true),
      () => `overrun retry did not verify off: ${JSON.stringify(supervisor.events)}`,
      6000,
    );
    assert.ok(supervisor.events.some((ev) => ev.type === "lease-overrun" && ev.results?.[0]?.verified === false), "first failed overrun attempt was recorded");
    assert.equal(ledger.entries().find((e) => e.requestId === lease.requestId)?.supervisorClearedReason, "lease-overrun");

    // Simulate a late in-flight IDENTIFY turning bay 5 back on after the overrun clear.
    lit.add("5");
    await waitFor(
      () => !lit.has("5") && supervisor.events.some((ev) => ev.type === "lease-overrun-again" && ev.results?.[0]?.verified === true),
      () => `late IDENTIFY after overrun was not re-cleared: ${JSON.stringify(supervisor.events)}`,
      5000,
    );
  } finally {
    clearInterval(beating);
    await supervisor.stop();
    server.close();
  }
});

test("#1702 supervisor recovers overrunning leases with stale or mismatched clearing claims, and watchdog clears stamp on failed clear", async (t) => {
  const appliance = await fakeAppliance();
  const { LedLedger, armedEntry, monoNow, bootId, writeDurable } = req("qa/ui-crawl/ledger");
  const { startLedSupervisor } = req("qa/ui-crawl/led-supervisor");
  const dir = tmpDir("stale-clearing");
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const ledger = new LedLedger(path.join(dir, "ledger.json"), { leaseMs: 500 });
  const beat = () => writeDurable(ledger.watchdogFile, JSON.stringify({ pid: process.pid, ownerPid: process.pid, bootId: bootId(), heartbeatMono: monoNow(), heartbeatAt: new Date().toISOString() }));
  beat();
  const beating = setInterval(beat, 100);
  const supervisor = await startLedSupervisor({ ledger, intervalMs: 50, graceMs: 100, verifyMs: 500, clearingTimeoutMs: 400 });
  try {
    // Bay 5 has a stale watchdog claim.
    const five = ledger.arm(armedEntry(`${appliance.origin}/api/slots/5/led?system_id=sys-a&enclosure_id=enc-1`, "main.led"));
    ledger.update({ origin: five.origin, path: five.path, system_id: five.system_id, enclosure_id: five.enclosure_id, requestId: five.requestId }, {
      clearingOwner: "watchdog",
      clearingAt: new Date(Date.now() - 10_000).toISOString(),
      clearingMono: monoNow() - 10_000,
      clearingBootId: bootId(),
      clearingRequestId: five.requestId,
    });
    appliance.lit.add("5");
    // Bay 6 has a fresh stamp, but for an older requestId.
    const six = ledger.arm(armedEntry(`${appliance.origin}/api/slots/6/led?system_id=sys-a&enclosure_id=enc-1`, "main.led"));
    ledger.update({ origin: six.origin, path: six.path, system_id: six.system_id, enclosure_id: six.enclosure_id, requestId: six.requestId }, {
      clearingOwner: "watchdog",
      clearingAt: new Date().toISOString(),
      clearingMono: monoNow(),
      clearingBootId: bootId(),
      clearingRequestId: "older-request-id",
    });
    appliance.lit.add("6");

    await waitFor(() => !appliance.lit.has("5") && !appliance.lit.has("6"), () => `stale/mismatched clearing stamps blocked recovery: ${JSON.stringify(supervisor.events)}`, 4000);
  } finally {
    clearInterval(beating);
    await supervisor.stop();
    appliance.server.close();
  }

  // The watchdog releases its claim even after a failed clear.
  let failAllClears = true;
  const wdServer = http.createServer((request, response) => {
    let body = "";
    request.on("data", (chunk) => { body += chunk; });
    request.on("end", () => {
      const url = new URL(request.url, "http://127.0.0.1");
      response.setHeader("Content-Type", "application/json");
      if (/^\/api\/slots\/\d+\/led$/.test(url.pathname) && request.method === "POST") {
        const payload = JSON.parse(body || "{}");
        if (failAllClears) {
          response.statusCode = 503;
          return response.end(JSON.stringify({ ok: false, detail: "busy" }));
        }
        return response.end(JSON.stringify({ ok: true, slot: 5, identify_active: false, requested_active: false, lease_generation: payload.lease_generation }));
      }
      if (url.pathname === "/api/inventory") {
        return response.end(JSON.stringify({ slots: [{ slot: 5, state: "healthy", identify_active: failAllClears }] }));
      }
      response.statusCode = 404;
      return response.end("{}");
    });
  });
  leftovers.push(() => { wdServer.closeAllConnections(); wdServer.close(); });
  const wdOrigin = await new Promise((resolve) => wdServer.listen(0, "127.0.0.1", () => resolve(`http://127.0.0.1:${wdServer.address().port}`)));
  const wdDir = tmpDir("wd-stamp");
  t.after(() => fs.rmSync(wdDir, { recursive: true, force: true }));
  const wdFile = path.join(wdDir, "ledger.json");
  const wdLedger = new LedLedger(wdFile);
  wdLedger.write([{ ...armedEntry(`${wdOrigin}/api/slots/5/led`, "led"), ownerPid: 2147483647, requestId: "req-wd-1", pending: true }]);
  const child = spawn(process.execPath, [
    path.join(root, "qa/ui-crawl/led-watchdog.js"), "--ledger", wdFile, "--owner", "2147483647", "--out", wdDir,
    "--poll-ms", "250", "--settle-ms", "40", "--recheck-ms", "40", "--verify-ms", "200", "--max-life-ms", "4000",
  ]);
  leftovers.push(() => child.kill("SIGKILL"));
  await waitFor(() => fs.existsSync(path.join(wdDir, "led-watchdog.json")), () => "watchdog never wrote failed receipt", 4000);
  const afterFail = wdLedger.entries()[0];
  assert.equal(afterFail.watchdogClearedAt, null, "failed clear must not stamp watchdogClearedAt");
  assert.equal(afterFail.clearingOwner, null, "failed clear must not leave the watchdog claim active");
  assert.equal(afterFail.clearingMono, null, "failed clear must not leave clearingMono stamped");
  // Now let CLEAR succeed and confirm watchdog stamps watchdogClearedAt + watchdogClearedRequestId.
  failAllClears = false;
  await waitFor(() => {
    const entry = wdLedger.entries()[0];
    return Boolean(entry && entry.watchdogClearedAt && entry.watchdogClearedRequestId === "req-wd-1");
  }, () => `watchdog did not verify and stamp cleared: ${JSON.stringify(wdLedger.entries())}`, 5000);
  child.kill("SIGKILL");
  await new Promise((resolve) => child.once("exit", resolve));
  wdServer.close();
});

// During setup the watchdog gets the full observation window for its first CLEAR/read.
// Switch to the short-grace supervisor only while that watchdog request is held.
const WATCHDOG_HANDOFF = { graceMs: 15_000, recheckStaleMs: 15_000 };

test("#1702 slow successful CLEAR refreshes watchdog ownership without duplicate CLEAR or false overrun abort", async (t) => {
  const lit = new Set(["5"]);
  let clearCount = 0;
  const releaseClear = Promise.withResolvers();
  const server = http.createServer((request, response) => {
    let body = "";
    request.on("data", (chunk) => { body += chunk; });
    request.on("end", async () => {
      const url = new URL(request.url, "http://127.0.0.1");
      response.setHeader("Content-Type", "application/json");
      const led = /^\/api\/slots\/(\d+)\/led$/.exec(url.pathname);
      if (led && request.method === "POST") {
        const payload = JSON.parse(body || "{}");
        if (payload.action === "CLEAR") {
          clearCount += 1;
          if (clearCount === 1) await releaseClear.promise;
          lit.delete(led[1]);
          return response.end(JSON.stringify({
            ok: true, slot: Number(led[1]), identify_active: false, requested_active: false, lease_generation: payload.lease_generation,
          }));
        }
      }
      if (url.pathname === "/api/inventory") {
        return response.end(JSON.stringify({ slots: [{ slot: 5, state: "healthy", identify_active: lit.has("5") }] }));
      }
      response.statusCode = 404;
      return response.end("{}");
    });
  });
  leftovers.push(() => { server.closeAllConnections(); server.close(); });
  const origin = await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(`http://127.0.0.1:${server.address().port}`)));

  const { LedLedger, armedEntry, monoNow } = req("qa/ui-crawl/ledger");
  const { startLedSupervisor } = req("qa/ui-crawl/led-supervisor");
  const dir = tmpDir("slow-clear-handoff");
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "ledger.json");
  const ledger = new LedLedger(file, { leaseMs: 500 });
  const watchdog = spawn(process.execPath, [
    path.join(root, "qa/ui-crawl/led-watchdog.js"), "--ledger", file, "--owner", String(process.pid), "--out", dir,
    "--poll-ms", "80", "--settle-ms", "150", "--recheck-ms", "150", "--verify-ms", "1000", "--request-ms", "5000", "--max-life-ms", "10000",
  ]);
  leftovers.push(() => watchdog.kill("SIGKILL"));
  await waitFor(() => ledger.watchdogAlive(process.pid), () => "watchdog did not start heartbeating", 4000);

  let supervisor = await startLedSupervisor({ ledger, ...WATCHDOG_HANDOFF });
  try {
    const lease = ledger.arm(armedEntry(`${origin}/api/slots/5/led?system_id=sys-a&enclosure_id=enc-1`, "main.led"));
    await waitFor(() => clearCount === 1, () => "watchdog CLEAR never arrived", 5000);
    assert.deepEqual(supervisor.events, []);
    await supervisor.stop();
    const clearingTimeoutMs = 1000;
    supervisor = await startLedSupervisor({
      ledger, intervalMs: 50, graceMs: 100, verifyMs: 1000, requestMs: 5000, clearingTimeoutMs, recheckMs: 150,
    });
    // Keep CLEAR in flight through a whole claim lifetime with the competing supervisor running.
    const refreshedAfter = monoNow() + clearingTimeoutMs;
    await waitFor(() => {
      const entry = ledger.entries().find((e) => e.requestId === lease.requestId);
      return clearCount > 1 || (entry?.clearingOwner === "watchdog" && entry.clearingMono >= refreshedAfter);
    }, () => "watchdog did not refresh its in-flight CLEAR claim", 4000);
    assert.equal(clearCount, 1, "supervisor must defer to the refreshed watchdog claim");
    releaseClear.resolve();
    await waitFor(() => {
      const entry = ledger.entries().find((e) => e.requestId === lease.requestId);
      return Boolean(entry && entry.watchdogClearedAt && entry.watchdogClearedRequestId === lease.requestId && !lit.has("5"));
    }, () => `slow CLEAR did not settle: clearCount=${clearCount} events=${JSON.stringify(supervisor.events)} entries=${JSON.stringify(ledger.entries())}`, 8000);

    // Let several supervisor ticks run after verification to ensure no late overrun triggers.
    await new Promise((resolve) => setTimeout(resolve, 350));
    assert.equal(clearCount, 1, "supervisor must not issue a duplicate CLEAR while the watchdog is actively clearing");
    assert.deepEqual(supervisor.events, [], "healthy slow CLEAR must not abort the crawl with lease-overrun");
    const settled = ledger.entries().find((e) => e.requestId === lease.requestId);
    assert.ok(Number.isFinite(settled.watchdogRecheckedMono), "watchdog stamps monotonic post-clear recheck progress");
  } finally {
    releaseClear.resolve();
    await supervisor.stop();
    watchdog.kill("SIGKILL");
    await new Promise((resolve) => watchdog.once("exit", resolve));
    server.close();
  }
});

test("#1702 supervisor recovers late IDENTIFY when watchdog verifies first CLEAR then stops recovery progress", async (t) => {
  const appliance = await fakeAppliance();
  const { LedLedger, armedEntry, monoNow, bootId, writeDurable } = req("qa/ui-crawl/ledger");
  const { startLedSupervisor } = req("qa/ui-crawl/led-supervisor");
  const dir = tmpDir("stalled-post-clear");
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "ledger.json");
  const ledger = new LedLedger(file, { leaseMs: 500 });
  const watchdog = spawn(process.execPath, [
    path.join(root, "qa/ui-crawl/led-watchdog.js"), "--ledger", file, "--owner", String(process.pid), "--out", dir,
    "--poll-ms", "80", "--settle-ms", "150", "--recheck-ms", "200", "--verify-ms", "500", "--max-life-ms", "10000",
  ]);
  leftovers.push(() => watchdog.kill("SIGKILL"));
  await waitFor(() => ledger.watchdogAlive(process.pid), () => "watchdog did not start heartbeating", 4000);

  // The watchdog owns the first CLEAR; test the supervisor's short stall window only after that handoff.
  const initialClearTimeoutMs = 5000;
  const supervisor = await startLedSupervisor({
    ledger, intervalMs: 50, graceMs: initialClearTimeoutMs, verifyMs: 500, recheckStaleMs: 300,
  });
  let stalledHeartbeat = null;
  let recoverySupervisor = null;
  try {
    appliance.lit.add("5");
    const lease = ledger.arm(armedEntry(`${appliance.origin}/api/slots/5/led?system_id=sys-a&enclosure_id=enc-1`, "main.led"));
    // Step 1: watchdog completes and verifies the first CLEAR and stamps watchdogClearedAt.
    await waitFor(() => {
      const entry = ledger.entries().find((e) => e.requestId === lease.requestId);
      return Boolean(entry && entry.watchdogClearedAt && entry.watchdogClearedRequestId === lease.requestId && !appliance.lit.has("5"));
    }, () => `watchdog did not complete initial clear: ${JSON.stringify(ledger.entries())}`, initialClearTimeoutMs);
    assert.deepEqual(supervisor.events, [], "no supervisor overrun before stall");

    // Step 2: transition cleanly (no race with watchdog SIGKILL) to a stalled
    // watchdog whose independent heartbeat timer keeps beating so
    // watchdogAlive() stays true while watchdogRecheckedMono stops advancing.
    await supervisor.stop();
    watchdog.kill("SIGKILL");
    await new Promise((resolve) => watchdog.once("exit", resolve));
    const beat = () => writeDurable(ledger.watchdogFile, JSON.stringify({
      pid: process.pid, ownerPid: process.pid, bootId: bootId(), heartbeatMono: monoNow(), heartbeatAt: new Date().toISOString(),
    }));
    beat();
    stalledHeartbeat = setInterval(beat, 60);
    recoverySupervisor = await startLedSupervisor({
      ledger, intervalMs: 50, graceMs: 100, verifyMs: 500, recheckStaleMs: 300,
    });

    // Step 3: a late IDENTIFY lights bay 5 again while the watchdog recovery loop is stalled.
    appliance.lit.add("5");
    await waitFor(
      () => !appliance.lit.has("5") && recoverySupervisor.events.some((ev) => ev.type === "lease-overrun-again" && ev.results?.[0]?.verified === true),
      () => `supervisor did not recover late IDENTIFY after watchdog recheck stalled: ${JSON.stringify(recoverySupervisor.events)}`,
      5000,
    );
  } finally {
    if (stalledHeartbeat) clearInterval(stalledHeartbeat);
    await supervisor.stop();
    if (recoverySupervisor) await recoverySupervisor.stop();
    if (watchdog.exitCode === null && watchdog.signalCode === null) {
      watchdog.kill("SIGKILL");
      await new Promise((resolve) => watchdog.once("exit", resolve));
    }
    appliance.server.close();
  }
});

test("#1702 overlapping slow post-clear readIdentify coordinates clearing ownership with zero duplicate CLEAR and no supervisor abort", async (t) => {
  const lit = new Set(["5"]);
  let clearCount = 0;
  let holdPostClearReads = false;
  const heldReads = [];
  let holdSecondClear = null;
  let secondClearArrived = false;
  const server = http.createServer((request, response) => {
    let body = "";
    request.on("data", (chunk) => { body += chunk; });
    request.on("end", async () => {
      const url = new URL(request.url, "http://127.0.0.1");
      response.setHeader("Content-Type", "application/json");
      const led = /^\/api\/slots\/(\d+)\/led$/.exec(url.pathname);
      if (led && request.method === "POST") {
        const payload = JSON.parse(body || "{}");
        if (payload.action === "CLEAR") {
          clearCount += 1;
          if (clearCount === 2 && holdSecondClear) {
            secondClearArrived = true;
            await holdSecondClear.promise;
          }
          lit.delete(led[1]);
          return response.end(JSON.stringify({
            ok: true, slot: Number(led[1]), identify_active: false, requested_active: false, lease_generation: payload.lease_generation,
          }));
        }
      }
      if (url.pathname === "/api/inventory") {
        if (holdPostClearReads && heldReads.length < 2) {
          const gate = Promise.withResolvers();
          heldReads.push(gate);
          const identifyActiveAtRead = lit.has("5");
          await gate.promise;
          return response.end(JSON.stringify({ slots: [{ slot: 5, state: "healthy", identify_active: identifyActiveAtRead }] }));
        }
        return response.end(JSON.stringify({ slots: [{ slot: 5, state: "healthy", identify_active: lit.has("5") }] }));
      }
      response.statusCode = 404;
      return response.end("{}");
    });
  });
  leftovers.push(() => { server.closeAllConnections(); server.close(); });
  const origin = await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(`http://127.0.0.1:${server.address().port}`)));

  const { LedLedger, armedEntry } = req("qa/ui-crawl/ledger");
  const { startLedSupervisor } = req("qa/ui-crawl/led-supervisor");
  const dir = tmpDir("overlap-read-identify");
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "ledger.json");
  const ledger = new LedLedger(file, { leaseMs: 500 });
  const watchdog = spawn(process.execPath, [
    path.join(root, "qa/ui-crawl/led-watchdog.js"), "--ledger", file, "--owner", String(process.pid), "--out", dir,
    "--poll-ms", "50", "--settle-ms", "150", "--recheck-ms", "200", "--verify-ms", "1500", "--request-ms", "5000", "--max-life-ms", "10000",
  ]);
  leftovers.push(() => watchdog.kill("SIGKILL"));
  await waitFor(() => ledger.watchdogAlive(process.pid), () => "watchdog did not start heartbeating", 4000);

  let supervisor = await startLedSupervisor({ ledger, ...WATCHDOG_HANDOFF });
  try {
    const lease = ledger.arm(armedEntry(`${origin}/api/slots/5/led?system_id=sys-a&enclosure_id=enc-1`, "main.led"));
    // Step 1: watchdog completes the initial CLEAR (#1) and stamps watchdogClearedMono.
    await waitFor(() => {
      const entry = ledger.entries().find((e) => e.requestId === lease.requestId);
      return Boolean(entry && entry.watchdogClearedAt && entry.watchdogClearedRequestId === lease.requestId && !lit.has("5"));
    }, () => `initial clear did not complete: clearCount=${clearCount} entries=${JSON.stringify(ledger.entries())}`, 5000);
    const firstClearedMono = ledger.entries().find((e) => e.requestId === lease.requestId).watchdogClearedMono;
    assert.equal(clearCount, 1);
    assert.deepEqual(supervisor.events, []);

    // Step 2: simulate a late IDENTIFY and hold BOTH post-clear readIdentify()
    // requests so watchdog (#0) and supervisor (#1) overlap in flight.
    lit.add("5");
    holdSecondClear = Promise.withResolvers();
    holdPostClearReads = true;
    await waitFor(() => heldReads.length === 1, () => "watchdog post-clear read never arrived", 5000);
    assert.deepEqual(supervisor.events, []);
    await supervisor.stop();
    supervisor = await startLedSupervisor({
      ledger, intervalMs: 40, graceMs: 100, verifyMs: 2000, requestMs: 5000, clearingTimeoutMs: 2000, recheckMs: 200, recheckStaleMs: 420,
    });
    await waitFor(() => heldReads.length === 2, () => `expected 2 overlapping post-clear reads, saw ${heldReads.length}`, 5000);

    // Release watchdog's read first: watchdog claims clearing ownership and starts CLEAR #2.
    heldReads[0].resolve();
    await waitFor(() => {
      const entry = ledger.entries().find((e) => e.requestId === lease.requestId);
      return secondClearArrived && entry && entry.clearingOwner === "watchdog" && entry.clearingRequestId === lease.requestId;
    }, () => `watchdog did not acquire clearing claim for CLEAR #2: clearCount=${clearCount} entries=${JSON.stringify(ledger.entries())}`, 5000);
    assert.equal(clearCount, 2);

    // Now release supervisor's overlapping slow read (which still reports identify_active: true)
    // WHILE watchdog holds the clearing claim and CLEAR #2 is in flight.
    heldReads[1].resolve();
    await sleep(250);
    assert.equal(clearCount, 2, "supervisor must not dispatch a duplicate CLEAR while watchdog holds clearing ownership");
    assert.deepEqual(supervisor.events, [], "supervisor must not emit lease-overrun-again when watchdog owns recovery");

    // Step 3: let watchdog's CLEAR #2 complete and verify off.
    holdPostClearReads = false;
    holdSecondClear.resolve();
    await waitFor(() => {
      const entry = ledger.entries().find((e) => e.requestId === lease.requestId);
      return Boolean(
        entry &&
        entry.clearingOwner === null &&
        entry.watchdogClearedAt &&
        entry.watchdogClearedMono > firstClearedMono &&
        !lit.has("5")
      );
    }, () => `CLEAR #2 did not settle: clearCount=${clearCount} events=${JSON.stringify(supervisor.events)} entries=${JSON.stringify(ledger.entries())}`, 5000);

    // Let several post-recovery ticks run and confirm 2 CLEARs total and zero aborts.
    await sleep(300);
    assert.equal(clearCount, 2, "expected exactly 2 CLEARs total (initial CLEAR + watchdog late-IDENTIFY recovery)");
    assert.deepEqual(supervisor.events, [], "healthy overlapping readIdentify must never abort the crawl");
    assert.equal(lit.has("5"), false);
  } finally {
    for (const gate of heldReads) gate.resolve();
    if (holdSecondClear) holdSecondClear.resolve();
    await supervisor.stop();
    watchdog.kill("SIGKILL");
    await new Promise((resolve) => watchdog.once("exit", resolve));
    server.close();
  }
});

test("#1702 supervisor skips duplicate CLEAR when slow readIdentify resolves after watchdog already finished recovery, and watchdog defers to active supervisor claim", async (t) => {
  const lit = new Set(["5"]);
  let clearCount = 0;
  let holdPostClearReads = false;
  const heldReads = [];
  const server = http.createServer((request, response) => {
    let body = "";
    request.on("data", (chunk) => { body += chunk; });
    request.on("end", async () => {
      const url = new URL(request.url, "http://127.0.0.1");
      response.setHeader("Content-Type", "application/json");
      const led = /^\/api\/slots\/(\d+)\/led$/.exec(url.pathname);
      if (led && request.method === "POST") {
        const payload = JSON.parse(body || "{}");
        if (payload.action === "CLEAR") {
          clearCount += 1;
          lit.delete(led[1]);
          return response.end(JSON.stringify({
            ok: true, slot: Number(led[1]), identify_active: false, requested_active: false, lease_generation: payload.lease_generation,
          }));
        }
      }
      if (url.pathname === "/api/inventory") {
        if (holdPostClearReads && heldReads.length < 2) {
          const gate = Promise.withResolvers();
          heldReads.push(gate);
          const identifyActiveAtRead = lit.has("5");
          await gate.promise;
          return response.end(JSON.stringify({ slots: [5, 6].map((slot) => ({ slot, state: "healthy", identify_active: slot === 5 ? identifyActiveAtRead : lit.has(String(slot)) })) }));
        }
        return response.end(JSON.stringify({ slots: [5, 6].map((slot) => ({ slot, state: "healthy", identify_active: lit.has(String(slot)) })) }));
      }
      response.statusCode = 404;
      return response.end("{}");
    });
  });
  leftovers.push(() => { server.closeAllConnections(); server.close(); });
  const origin = await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(`http://127.0.0.1:${server.address().port}`)));

  const { LedLedger, armedEntry, monoNow, bootId } = req("qa/ui-crawl/ledger");
  const { startLedSupervisor } = req("qa/ui-crawl/led-supervisor");
  const dir = tmpDir("post-finish-overlap");
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "ledger.json");
  const ledger = new LedLedger(file, { leaseMs: 500 });
  const watchdog = spawn(process.execPath, [
    path.join(root, "qa/ui-crawl/led-watchdog.js"), "--ledger", file, "--owner", String(process.pid), "--out", dir,
    "--poll-ms", "50", "--settle-ms", "150", "--recheck-ms", "200", "--verify-ms", "1500", "--request-ms", "5000", "--max-life-ms", "10000",
  ]);
  leftovers.push(() => watchdog.kill("SIGKILL"));
  await waitFor(() => ledger.watchdogAlive(process.pid), () => "watchdog did not start heartbeating", 4000);

  let supervisor = await startLedSupervisor({ ledger, ...WATCHDOG_HANDOFF });
  try {
    const lease = ledger.arm(armedEntry(`${origin}/api/slots/5/led?system_id=sys-a&enclosure_id=enc-1`, "main.led"));
    await waitFor(() => {
      const entry = ledger.entries().find((e) => e.requestId === lease.requestId);
      return Boolean(entry && entry.watchdogClearedAt && entry.watchdogClearedRequestId === lease.requestId && !lit.has("5"));
    }, () => `initial clear did not complete: ${JSON.stringify(ledger.entries())}`, 5000);
    const firstClearedMono = ledger.entries().find((e) => e.requestId === lease.requestId).watchdogClearedMono;

    // Hold both reads; let watchdog finish CLEAR #2 AND release its clearing claim
    // BEFORE releasing supervisor's stale read (which captured identify_active: true).
    lit.add("5");
    holdPostClearReads = true;
    await waitFor(() => heldReads.length === 1, () => "watchdog post-clear read never arrived", 5000);
    assert.deepEqual(supervisor.events, []);
    await supervisor.stop();
    supervisor = await startLedSupervisor({
      ledger, intervalMs: 40, graceMs: 100, verifyMs: 2000, requestMs: 5000, clearingTimeoutMs: 2000, recheckMs: 200, recheckStaleMs: 420,
    });
    await waitFor(() => heldReads.length === 2, () => `expected 2 overlapping reads, saw ${heldReads.length}`, 5000);

    holdPostClearReads = false;
    heldReads[0].resolve();
    await waitFor(() => {
      const entry = ledger.entries().find((e) => e.requestId === lease.requestId);
      return Boolean(entry && entry.clearingOwner === null && entry.watchdogClearedMono > firstClearedMono && !lit.has("5"));
    }, () => `watchdog did not finish CLEAR #2: clearCount=${clearCount} entries=${JSON.stringify(ledger.entries())}`, 5000);
    assert.equal(clearCount, 2);

    // Release supervisor's stale read after watchdog already cleared & released claim.
    heldReads[1].resolve();
    await sleep(300);
    assert.equal(clearCount, 2, "stale supervisor read after watchdog finished recovery must not dispatch CLEAR");
    assert.deepEqual(supervisor.events, [], "stale supervisor read must not abort the crawl");

    // Verify watchdog also respects an active supervisor clearing claim on a live owner
    // (stop the real supervisor worker so only the synthetic supervisor claim holds bay 6).
    await supervisor.stop();
    ledger.supervisor = { alive: () => true };
    const six = ledger.arm(armedEntry(`${origin}/api/slots/6/led?system_id=sys-a&enclosure_id=enc-1`, "main.led"));
    lit.add("6");
    const nowMono = monoNow();
    const skipped = ledger.update({ origin: six.origin, path: six.path, system_id: six.system_id, enclosure_id: six.enclosure_id, requestId: six.requestId }, () => null);
    assert.equal(skipped, 0, "conditional ledger.update returning null must not modify entry");
    const claimed = ledger.update({ origin: six.origin, path: six.path, system_id: six.system_id, enclosure_id: six.enclosure_id, requestId: six.requestId }, () => ({
      clearingOwner: "supervisor",
      clearingAt: new Date().toISOString(),
      clearingMono: nowMono,
      clearingStartedMono: nowMono,
      clearingBootId: bootId(),
      clearingRequestId: six.requestId,
    }));
    assert.equal(claimed, 1);
    const clearsBeforeSix = clearCount;
    await sleep(750); // past 500ms leaseMs + several watchdog polls
    assert.equal(clearCount, clearsBeforeSix, "watchdog must not dispatch CLEAR while live supervisor holds clearing ownership");
    // Once the supervisor claim is released, the watchdog promptly clears bay 6.
    ledger.update({ origin: six.origin, path: six.path, system_id: six.system_id, enclosure_id: six.enclosure_id, requestId: six.requestId }, {
      clearingOwner: null, clearingAt: null, clearingMono: null, clearingStartedMono: null, clearingBootId: null, clearingRequestId: null,
    });
    await waitFor(() => !lit.has("6") && clearCount === clearsBeforeSix + 1, () => `watchdog did not clear bay 6 after claim release: clearCount=${clearCount}`, 4000);
  } finally {
    for (const gate of heldReads) gate.resolve();
    await supervisor.stop();
    watchdog.kill("SIGKILL");
    await new Promise((resolve) => watchdog.once("exit", resolve));
    server.close();
  }
});

test("#1702 supervisor respects watchdog clearing claim written while waiting on the ledger lock", async (t) => {
  let clearCount = 0;
  let holdRead = null;
  let readHeld = false;
  const server = http.createServer((request, response) => {
    let body = "";
    request.on("data", (chunk) => { body += chunk; });
    request.on("end", async () => {
      const url = new URL(request.url, "http://127.0.0.1");
      response.setHeader("Content-Type", "application/json");
      const led = /^\/api\/slots\/(\d+)\/led$/.exec(url.pathname);
      if (led && request.method === "POST") {
        const payload = JSON.parse(body || "{}");
        if (payload.action === "CLEAR") clearCount += 1;
        return response.end(JSON.stringify({
          ok: true, slot: Number(led[1]), identify_active: false, requested_active: false, lease_generation: payload.lease_generation,
        }));
      }
      if (url.pathname === "/api/inventory") {
        if (holdRead && !readHeld) {
          readHeld = true;
          await holdRead.promise;
        }
        return response.end(JSON.stringify({ slots: [{ slot: 5, state: "healthy", identify_active: true }] }));
      }
      response.statusCode = 404;
      return response.end("{}");
    });
  });
  leftovers.push(() => { server.closeAllConnections(); server.close(); });
  const origin = await new Promise((resolve) => server.listen(0, "127.0.0.1", () => resolve(`http://127.0.0.1:${server.address().port}`)));

  const { LedLedger, armedEntry, monoNow, bootId, writeDurable } = req("qa/ui-crawl/ledger");
  const { startLedSupervisor } = req("qa/ui-crawl/led-supervisor");
  const dir = tmpDir("lock-contention");
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  const file = path.join(dir, "ledger.json");
  const ledger = new LedLedger(file, { leaseMs: 500 });
  const currentBoot = bootId();
  const beatTimer = setInterval(() => {
    writeDurable(ledger.watchdogFile, JSON.stringify({ pid: process.pid, ownerPid: process.pid, bootId: currentBoot, heartbeatMono: monoNow(), at: new Date().toISOString() }, null, 1));
  }, 100);
  writeDurable(ledger.watchdogFile, JSON.stringify({ pid: process.pid, ownerPid: process.pid, bootId: currentBoot, heartbeatMono: monoNow(), at: new Date().toISOString() }, null, 1));
  t.after(() => clearInterval(beatTimer));

  holdRead = Promise.withResolvers();
  const supervisor = await startLedSupervisor({
    ledger, intervalMs: 40, graceMs: 100, verifyMs: 1500, requestMs: 5000, clearingTimeoutMs: 4000, recheckMs: 150, recheckStaleMs: 300,
  });
  let lockHeld = false;
  try {
    const lease = ledger.arm(armedEntry(`${origin}/api/slots/5/led?system_id=sys-a&enclosure_id=enc-1`, "main.led"));
    // Mark the lease as previously cleared by watchdog with a stale recheck so
    // the supervisor runs readIdentify() and then contends for the ledger lock.
    const staleMono = monoNow() - 1000;
    const staleIso = new Date(Date.now() - 1000).toISOString();
    ledger.update({ origin: lease.origin, path: lease.path, system_id: lease.system_id, enclosure_id: lease.enclosure_id, requestId: lease.requestId }, {
      watchdogClearedAt: staleIso,
      watchdogClearedMono: staleMono,
      watchdogClearedBootId: currentBoot,
      watchdogClearedRequestId: lease.requestId,
      watchdogRecheckedAt: staleIso,
      watchdogRecheckedMono: staleMono,
      watchdogRecheckedBootId: currentBoot,
      watchdogRecheckedRequestId: lease.requestId,
    });

    await waitFor(() => readHeld, () => "supervisor did not start readIdentify", 4000);
    // Hold the ledger lock BEFORE releasing readIdentify so the supervisor waits
    // on the lock while a newer watchdog clearing claim is written under the lock.
    fs.writeFileSync(ledger.lockFile, String(process.pid), { flag: "wx", mode: 0o600 });
    lockHeld = true;
    holdRead.resolve();
    await sleep(120);

    const claimMono = monoNow();
    const claimIso = new Date().toISOString();
    const doc = JSON.parse(fs.readFileSync(file, "utf8"));
    for (const entry of doc.armed) {
      if (entry.requestId === lease.requestId) {
        Object.assign(entry, {
          clearingOwner: "watchdog",
          clearingAt: claimIso,
          clearingMono: claimMono,
          clearingStartedMono: claimMono,
          clearingBootId: currentBoot,
          clearingRequestId: lease.requestId,
        });
      }
    }
    writeDurable(file, JSON.stringify(doc, null, 1));
    fs.unlinkSync(ledger.lockFile);
    lockHeld = false;

    await sleep(300);
    assert.equal(clearCount, 0, "supervisor must not dispatch CLEAR when watchdog claimed ownership while supervisor waited on the ledger lock");
    assert.deepEqual(supervisor.events, [], "supervisor must not emit lease-overrun-again on lock contention with a valid watchdog claim");
    const after = ledger.entries().find((e) => e.requestId === lease.requestId);
    assert.equal(after.clearingOwner, "watchdog", "watchdog clearing claim must remain intact");
  } finally {
    if (holdRead) holdRead.resolve();
    if (lockHeld) {
      try { fs.unlinkSync(ledger.lockFile); } catch {}
    }
    clearInterval(beatTimer);
    await supervisor.stop();
    server.close();
  }
});
