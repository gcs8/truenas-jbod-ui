"use strict";

// The crawler's own rule (#1117, #1118, #1120): against anything but its
// synthetic fixture it only reads. A light, a write or a forbidden route never
// leaves the browser, whatever the state or the caller declares, so a run that
// is killed leaves nothing to undo. Also: a route's class has to agree with the
// app's own code, and what an older crawler left behind stops the next start.
// No browser; the CLI runs against a counting server on 127.0.0.1.

const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");

const root = path.resolve(__dirname, "..", "..");
const req = (rel) => require(path.join(root, rel));
const LIVE = "http://ui.example.test";
const FIXTURE = "https://ui.synthetic.invalid";
const SCOPE = "system_id=sys-a&enclosure_id=enc-1";
const BIND = { system_id: "sys-a", enclosure_id: "enc-1" };

function tmpDir(t) {
  const dir = fs.mkdtempSync(path.join(process.env.TMPDIR || os.tmpdir(), "uic-reads-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

// Every change a state of the inventory can declare, with the exact window
// open for it: on main each of these was admitted on a real host.
const CHANGES = [
  ["led", { method: "POST", path: "/api/slots/5/led", body_json: { action: "IDENTIFY" } }, "/api/slots/5/led"],
  ["app-write", { method: "POST", path: "/api/slots/5/mapping", body_json: { clear_identify_after_save: false } }, "/api/slots/5/mapping"],
  ["app-write", { method: "DELETE", path: "/api/slots/5/mapping" }, "/api/slots/5/mapping"],
  ["app-write", { method: "POST", path: "/api/sas-fabric/aliases", body_json: { object_id: "enc-1" } }, "/api/sas-fabric/aliases"],
];

test("a declared, exactly bound light or write is refused on a real host and admitted on the fixture", () => {
  const { RequestGuard } = req("qa/ui-crawl/guard");
  for (const [cls, rule, route] of CHANGES) {
    for (const [origin, allowed] of [[LIVE, false], ["http://127.0.0.1:8080", false], ["https://ui.synthetic.invalid.example.test", false],
      ["http://ui.synthetic.invalid", false], ["https://ui.synthetic.invalid:8443", false], ["https://prod.synthetic.invalid", false], [FIXTURE, true]]) {
      const guard = new RequestGuard({ origins: { ui: origin } });
      guard.openWrites("state", [{ ...rule, max: 1 }], [], { bind: BIND, classes: [cls] });
      const verdict = guard.admit({ method: rule.method, url: `${origin}${route}?${SCOPE}`, body: JSON.stringify(rule.body_json || {}) });
      assert.equal(verdict.allowed, allowed, `${rule.method} ${route} on ${origin}: ${verdict.reason}`);
      if (!allowed) assert.match(verdict.reason, /on a real system; only the synthetic fixture may be changed/);
    }
  }
});

test("the transport never forwards a write when there is no fixture to answer it", async () => {
  const { installRoutes } = req("qa/ui-crawl/transport");
  const { RequestGuard } = req("qa/ui-crawl/guard");
  let handler;
  const guard = new RequestGuard({ origins: { ui: FIXTURE } });
  guard.openWrites("state", [{ ...CHANGES[0][1], max: 1 }], [], { bind: BIND });
  const stats = { blocked: [], writes: [], routeErrors: [] };
  await installRoutes({ route: async (_pattern, callback) => { handler = callback; }, routeWebSocket: async () => {} }, { guard, origins: { ui: FIXTURE }, stats });
  const calls = [];
  const call = (name) => async () => { calls.push(name); };
  await handler({
    request: () => ({ method: () => "POST", url: () => `${FIXTURE}/api/slots/5/led?${SCOPE}`, postData: () => '{"action":"IDENTIFY"}' }),
    fetch: call("fetch"), continue: call("continue"), fulfill: call("fulfill"), abort: call("abort"),
  });
  assert.deepEqual(calls, ["abort"]);
  assert.deepEqual(stats.writes, []);
  assert.match(stats.routeErrors.join(), /without the synthetic fixture is refused/);
});

// The live transport with a stack that gives `answer` to everything.
async function liveTransport(answer) {
  const { installRoutes, ReadCache } = req("qa/ui-crawl/transport");
  const stats = { blocked: [], writes: [], routeErrors: [] };
  const cache = new ReadCache();
  const calls = [];
  let handler;
  let onSocket;
  const context = { route: async (_pattern, callback) => { handler = callback; }, routeWebSocket: async (_pattern, callback) => { onSocket = callback; } };
  await installRoutes(context, { guard: { admit: () => ({ allowed: true, cls: "read" }) }, origins: { ui: LIVE }, cache, stats });
  const send = (method, target) => handler({
    request: () => ({ method: () => method, url: () => `${LIVE}${target}`, postData: () => (method === "POST" ? "{}" : null) }),
    fetch: async (options) => {
      calls.push(`fetch maxRedirects ${options.maxRedirects}`);
      return { status: () => answer.status, headers: () => ({ location: answer.location }), body: async () => Buffer.from("{}") };
    },
    fulfill: async ({ status }) => { calls.push(`fulfill ${status}`); },
    continue: async () => { calls.push("continue"); },
    abort: async () => { calls.push("abort"); },
  });
  return { stats, cache, calls, send, openSocket: (socket) => onSocket(socket) };
}

test("#1120 a redirect from a real system never reaches the browser or the cache, and fails the run", async () => {
  const { evaluateGate } = req("qa/ui-crawl/gate");
  const light = "/api/slots/5/led";
  for (const [method, route, status, location, target] of [
    ["POST", "/api/slots/smart-batch", 307, `${light}?${SCOPE}`, light], // cached answers
    ["POST", "/api/admin/system-setup/sudoers-preview", 308, "/api/admin/backups/run", "/api/admin/backups/run"], // not cached
    ["GET", "/", 302, "https://sign-in.example.test/login?token=secret", "https://sign-in.example.test/login"],
    ["GET", "/api/inventory", 301, undefined, "no address"],
    ["GET", "/static/app.js", 302, "http://[", "an unreadable address"],
  ]) {
    const { stats, cache, calls, send } = await liveTransport({ status, location });
    await send(method, `${route}?${SCOPE}`);
    assert.deepEqual(calls, ["fetch maxRedirects 0", "abort"], route);
    assert.equal(cache.entries.size, 0);
    assert.deepEqual(stats.blocked, [`${method} ${route} (answered ${status}, a redirect to ${target}; not followed)`]);
    const gate = evaluateGate({ stats });
    assert.equal(gate.exitCode, 2);
    assert.match(gate.failures.join(), /blocked request: .* a redirect to/);
  }
  for (const [route, status] of [["/", 200], ["/api/inventory", 304]]) { // a 304 is no redirect; it has no body to cache
    const { stats, cache, calls, send } = await liveTransport({ status });
    await send("GET", route);
    assert.deepEqual([calls, stats.blocked, cache.entries.size], [["fetch maxRedirects 0", `fulfill ${status}`], [], 0]);
  }
});

test("#1120 a WebSocket is closed on a real system and fails the run", async () => {
  const { stats, openSocket } = await liveTransport({ status: 200 });
  let closed = 0;
  await openSocket({ url: () => "ws://ui.example.test/live?token=secret", close: () => { closed += 1; } });
  assert.equal(closed, 1);
  assert.deepEqual(stats.blocked, ["WebSocket /live (not allowed on a real system)"]);
});

test("#1120 discovery does not follow a redirect", async (t) => {
  const { discoveryFetch } = req("scripts/ui_crawl");
  const foreign = await countingServer(t);
  const server = http.createServer((_request, response) => response.writeHead(302, { Location: `${foreign.origin}/other?token=secret` }).end());
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => { server.closeAllConnections(); server.close(); });
  await assert.rejects(discoveryFetch(`http://127.0.0.1:${server.address().port}/`), (error) => {
    assert.equal(error.message, `GET / answered 302, a redirect to ${foreign.origin}/other; not followed`);
    return true;
  });
  assert.deepEqual(foreign.seen, []);
});

test("#1120 a reading class has to agree with the app's own code", () => {
  const routes = req("qa/ui-crawl/routes");
  const manifest = routes.loadManifest();
  const scanned = routes.scanRoutes(root, manifest);
  assert.deepEqual(routes.checkManifest(scanned, manifest), []);
  const relabel = (service, method, route, cls) => {
    const copy = structuredClone(manifest);
    copy.routes.find((entry) => entry.service === service && entry.method === method && entry.path === route).class = cls;
    return routes.checkManifest(scanned, copy).join("\n");
  };
  for (const cls of ["read", "read-post", "read-heavy", "appliance-load"]) {
    assert.match(relabel("ui", "POST", "/api/slots/{slot}/led", cls), /the app guards it as a write or a sign-in/, cls);
    assert.match(relabel("ui", "DELETE", "/api/slots/{slot}/mapping", cls), /the app guards it as a write or a sign-in/, cls);
    assert.match(relabel("ui", "GET", "/api/read-ui/auth/verify", cls), /the app guards it as a write or a sign-in/, cls);
    // Admin and History guard a whole service, not a route, so the method decides.
    assert.match(relabel("admin", "POST", "/api/admin/system-setup", cls), /a POST counts as a change unless READING_NON_GET/, cls);
    assert.match(relabel("admin", "PUT", "/api/admin/backups/policy", cls), /a PUT counts as a change unless READING_NON_GET/, cls);
    assert.match(relabel("history", "POST", "/api/history/refresh", cls), /a POST counts as a change unless READING_NON_GET/, cls);
  }
  assert.equal(relabel("ui", "POST", "/api/slots/{slot}/led", "forbidden"), "", "a stricter class is always fine");
  // A route that is not a plain read can never be labelled as one by mistake.
  for (const entry of manifest.routes.filter(({ class: cls }) => !["read", "read-post"].includes(cls))) {
    for (const cls of ["read", "read-post"]) assert.notEqual(relabel(entry.service, entry.method, entry.path, cls), "", `${entry.service} ${entry.method} ${entry.path} as ${cls}`);
  }
  // Nor can the flag that makes a cached read ask the appliance.
  const flag = structuredClone(manifest);
  flag.routes.find((entry) => entry.path === "/api/inventory").query_classes.force = "read";
  assert.match(routes.checkManifest(scanned, flag).join(), /may only make the class stricter/);
  // A new GET that is not a plain read has to be named in NOT_PLAIN_GET.
  const fresh = routes.scanRouteSource("app/y.py", '@router.get("/api/y")\nasync def y():\n    return 1\n', "ui");
  assert.match(routes.checkManifest(fresh, { routes: [{ service: "ui", method: "GET", path: "/api/y", class: "appliance-load", why: "w", fingerprint: fresh.routes[0].fingerprint }] }).join(), /change NOT_PLAIN_GET/);
  // A handler that gains the app's write guard no longer passes as a read.
  const source = '@router.get("/api/x", dependencies=[Depends(require_read_ui_mutation_authorization)])\nasync def x():\n    return 1\n';
  const guarded = routes.scanRouteSource("app/x.py", source, "ui");
  const entry = { service: "ui", method: "GET", path: "/api/x", class: "read", why: "w", fingerprint: guarded.routes[0].fingerprint };
  assert.match(routes.checkManifest(guarded, { routes: [entry] }).join(), /classed read, but the app guards it/);
});

// ------------------------------------------- what an older crawler left ----

const LIGHT = { armed: [{ origin: LIVE, path: "/api/slots/7/led", slot: "7", system_id: "sys-a", enclosure_id: "enc-1", pending: false }] };
const NOTE = { version: 1, pid: 1, ui: LIVE, system: "sys-a", enclosure: "enc-1", state: "main.mapping.notes", object: "5", prior: null };
const NAME = { ...NOTE, state: "main.rename.save", object: "enc-1", prior: "Rack 2 top" };

test("#1117 #1118 leftovers names each light, note and name to check, and an unreadable record counts as one", (t) => {
  const { leftovers } = req("qa/ui-crawl/leftovers");
  const dir = tmpDir(t);
  const ledLedger = path.join(dir, "ledger.json");
  const writeRecord = path.join(dir, "write.json");
  const found = () => leftovers({ ledLedger, writeRecord }).join("\n");
  assert.equal(found(), "");
  fs.writeFileSync(ledLedger, JSON.stringify({ armed: [] }));
  assert.equal(found(), "", "an empty record is a clean one");
  fs.writeFileSync(ledLedger, JSON.stringify(LIGHT));
  assert.match(found(), /light on: bay 7, system sys-a, enclosure enc-1\. Turn it off in the app/);
  for (const broken of ["", "{", "null", "false", "0", '""', "[]", "{}", '{"armed":{}}']) {
    fs.writeFileSync(ledLedger, broken);
    assert.match(found(), /cannot be read; .*Check the lights/, JSON.stringify(broken));
  }
  fs.writeFileSync(ledLedger, JSON.stringify({ armed: [null, {}, { slot: "x" }, LIGHT.armed[0]] }));
  assert.equal(found().match(/damaged entry; .*Check every light/g).length, 3);
  assert.match(found(), /bay 7/);
  assert.doesNotMatch(found(), /undefined|null/);
  fs.unlinkSync(ledLedger);
  fs.writeFileSync(writeRecord, JSON.stringify(NOTE));
  assert.match(found(), /note of bay 5, system sys-a, enclosure enc-1\. It had none before: clear it/);
  fs.writeFileSync(writeRecord, JSON.stringify(NAME));
  assert.match(found(), /name of enclosure enc-1, .*It was "Rack 2 top": restore it/);
  const without = (record, key) => JSON.stringify({ ...record, [key]: undefined });
  for (const broken of ["", "{", "null", "false", "0", '""', "[]", "{}", without(NOTE, "object"), without(NAME, "object"), without(NAME, "prior")]) {
    fs.writeFileSync(writeRecord, broken);
    assert.match(found(), /the record cannot be read/, JSON.stringify(broken));
    assert.doesNotMatch(found(), /undefined/, broken);
  }
});

async function countingServer(t) {
  const seen = [];
  const server = http.createServer((request, response) => {
    seen.push(`${request.method} ${request.url}`);
    response.end('<select id="system-select"><option value="sys-a">A</option></select>');
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(() => { server.closeAllConnections(); server.close(); });
  return { seen, origin: `http://127.0.0.1:${server.address().port}` };
}

function cli(home, args) {
  return new Promise((resolve) => {
    const child = spawn(process.execPath, [path.join(root, "scripts/ui_crawl.js"), ...args], { env: { ...process.env, HOME: home, BROWSER_CDP_URL: "" }, stdio: ["ignore", "ignore", "pipe"] });
    let text = "";
    child.stderr.on("data", (chunk) => { text += chunk; });
    child.on("exit", (status) => resolve({ status, text }));
  });
}

test("#1117 #1118 a live start with a leftover says so, sends nothing and leaves the record alone", async (t) => {
  const { seen, origin } = await countingServer(t);
  for (const [file, record, text] of [["ledger.json", LIGHT, /bay 7/], [".tnj-crawl-write.json", NOTE, /bay 5/], [".tnj-crawl-write.json", NAME, /Rack 2 top/]]) {
    const home = tmpDir(t);
    const ledger = path.join(home, "ledger.json");
    const before = JSON.stringify(record);
    fs.writeFileSync(path.join(home, file), before);
    const run = await cli(home, ["--ui", origin, "--out", path.join(home, "out"), "--led-ledger", ledger]);
    assert.equal(run.status, 3, run.text);
    assert.match(run.text, text);
    assert.match(run.text, /Nothing was crawled/);
    assert.equal(fs.readFileSync(path.join(home, file), "utf8"), before);
    const receipt = JSON.parse(fs.readFileSync(path.join(home, "out", "receipt.json"), "utf8"));
    assert.deepEqual([receipt.stage, receipt.exitCode, receipt.ledCleanup.ok], ["leftovers", 3, false]);
    assert.equal((await cli(home, ["--led-sweep", "--led-ledger", ledger, "--out", path.join(home, "sweep")])).status, 3);
  }
  assert.deepEqual(seen, [], "no request, not even a CLEAR");
});

test("a damaged record stops --led-sweep and a live start too", async (t) => {
  const { seen, origin } = await countingServer(t);
  const home = tmpDir(t);
  const ledger = path.join(home, "ledger.json");
  for (const broken of ["false", "0", '""', "[]"]) {
    fs.writeFileSync(ledger, broken);
    assert.equal((await cli(home, ["--led-sweep", "--led-ledger", ledger, "--out", path.join(home, "sweep")])).status, 3, broken);
    assert.equal((await cli(home, ["--ui", origin, "--led-ledger", ledger, "--out", path.join(home, "out")])).status, 3, broken);
  }
  assert.deepEqual(seen, []);
});

test("--led-sweep without a leftover succeeds with the receipt its callers read", async (t) => {
  const home = tmpDir(t);
  const run = await cli(home, ["--led-sweep", "--led-ledger", path.join(home, "none.json"), "--out", path.join(home, "sweep")]);
  assert.equal(run.status, 0, run.text);
  const receipt = JSON.parse(fs.readFileSync(path.join(home, "sweep", "receipt.json"), "utf8"));
  assert.deepEqual(receipt.ledCleanup, { ok: true, armed: 0 });
});
