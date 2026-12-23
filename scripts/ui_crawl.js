#!/usr/bin/env node
"use strict";

// UI coverage crawler CLI (#ui-coverage). See CONTRIBUTING.md, UI coverage.
//
// Synthetic fixture (no stack):
//   python scripts/build_ui_crawl_fixture.py --output "$TMP/fixture.json"
//   node scripts/ui_crawl.js --fixture "$TMP/fixture.json" --out "$TMP/crawl" --ci
// Live stack (reads only):
//   node scripts/ui_crawl.js --ui http://127.0.0.1:8080 --history http://127.0.0.1:8081 --out "$TMP/crawl"
// A remote browser is used when the environment variable named by --cdp-env
// (default BROWSER_CDP_URL) is set; its value is never printed.
//
// A live crawl never turns on a light and never saves anything (#1117, #1118):
// --allow works with --fixture only, and the request guard refuses such a
// request to any host but the fixture's own. However a run ends, there is
// nothing to undo. Crawlers up to v0.24.8 could do both and kept a record until
// it was undone; a live start that finds one says what to check and stops
// (qa/ui-crawl/leftovers.js). --led-ledger FILE names that crawler's light
// record, and --led-sweep only looks and does not crawl.
// Exit status (#1119): 0 ok, 1 crawl errors, 2 safety gate failed (a live
// discovery failure or a live crawl that ran no state included), 3 an earlier
// crawler left something to check; 128+n after a signal.

const fs = require("node:fs");
const path = require("node:path");
const { loadInventory, validateInventory, expandStates, selectStates } = require("../qa/ui-crawl/inventory");
const controls = require("../qa/ui-crawl/controls");
const routes = require("../qa/ui-crawl/routes");
const { leftovers } = require("../qa/ui-crawl/leftovers");
const { chromium } = require("@playwright/test");
const { EXIT } = require("../qa/ui-crawl/gate");
const { BUSY_RETRY, busyRetryWaitMs } = require("../qa/ui-crawl/driver");
const { RequestGuard } = require("../qa/ui-crawl/guard");
const { installRoutes, fixtureHandler, ReadCache } = require("../qa/ui-crawl/transport");
const { reachProblems } = require("../qa/ui-crawl/reach");
const { Crawler, viewBoundEnclosure } = require("../qa/ui-crawl/crawler");
const { writeReport, mergeReports } = require("../qa/ui-crawl/report");

const FIXTURE_ORIGINS = {
  ui: "https://ui.synthetic.invalid",
  history: "https://history.synthetic.invalid",
  admin: "https://admin.synthetic.invalid",
  "admin-kubernetes": "https://admin-kubernetes.synthetic.invalid",
  "admin-unknown": "https://admin-unknown.synthetic.invalid",
  offline: "https://offline.synthetic.invalid",
  // build_current_source_browser_fixture renders static URLs on this host.
  assets: "https://synthetic.invalid",
  // Fixture variants for states that need another configuration (Sol #1108).
  "ui-write-sign-in": "https://ui-write-sign-in.synthetic.invalid",
  "ui-storage-views-error": "https://ui-storage-views-error.synthetic.invalid",
  // A QuantaStor system with LED-capable bays: the page sends a forced
  // inventory read at startup (Sol #1108), declared in pages.main.load_requests.
  "ui-quantastor": "https://ui-quantastor.synthetic.invalid",
  // 24 narrow 2.5-inch sleds, where heat values once wrapped mid-number (#1145).
  "ui-dense-sleds": "https://ui-dense-sleds.synthetic.invalid",
  // A fabric with links and bay nodes, so Topology draws them (#937).
  "ui-fabric-topology": "https://ui-fabric-topology.synthetic.invalid",
};
const REPO_ROOT = path.resolve(__dirname, "..");

function parseArgs(argv) {
  const args = { pages: null, states: null, widths: null, systems: null, allow: [], paceMs: null, cdpEnv: "BROWSER_CDP_URL", axe: true };
  for (let i = 0; i < argv.length; i += 1) {
    const flag = argv[i];
    const next = () => argv[++i];
    if (flag === "--fixture") args.fixture = next();
    else if (flag === "--ui") args.ui = next().replace(/\/$/, "");
    else if (flag === "--history") args.history = next().replace(/\/$/, "");
    else if (flag === "--admin") args.admin = next().replace(/\/$/, "");
    else if (flag === "--out") args.out = next();
    else if (flag === "--pages") args.pages = next().split(",");
    else if (flag === "--states") args.states = next().split(",");
    else if (flag === "--widths") args.widths = next().split(",").map(Number);
    else if (flag === "--systems") args.systems = next().split(",");
    else if (flag === "--allow") args.allow = next().split(",").filter(Boolean);
    else if (flag === "--confirm-preview") args.confirmPreview = true;
    else if (flag === "--downloads") args.downloads = true;
    else if (flag === "--baseline") args.baseline = next();
    else if (flag === "--ci") args.ci = true;
    else if (flag === "--tier") args.tier = next();
    else if (flag === "--no-axe") args.axe = false;
    else if (flag === "--pace-ms") args.paceMs = Number(next());
    else if (flag === "--cdp-env") args.cdpEnv = next();
    else if (flag === "--label") args.label = next();
    else if (flag === "--appliance-load") args.applianceLoad = true;
    else if (flag === "--scopes") args.scopes = next();
    else if (flag === "--merge") args.merge = next().split(",");
    else if (flag === "--led-ledger") args.ledLedger = next();
    else if (flag === "--led-sweep") args.ledSweep = true;
    else throw new Error(`unknown argument ${flag}`);
  }
  if (!args.out) throw new Error("--out is required");
  if (args.merge) return args;
  if (args.ledSweep) {
    if (!args.ledLedger) throw new Error("--led-sweep needs --led-ledger");
    return args;
  }
  if (!args.fixture && !args.ui) throw new Error("give --fixture or --ui");
  if (args.allow.includes("forbidden")) throw new Error("forbidden states are never actuated");
  for (const cls of args.allow) if (!["app-write-revert", "led"].includes(cls)) throw new Error(`unknown class ${cls}`);
  if (args.allow.length && !args.fixture) throw new Error("--allow works with --fixture only; a live crawl only reads");
  return args;
}

// Codex PRRT_kwDOSAqK-M61Jv7a: every discovery read checks its HTTP status.
// A busy or other 5xx answer is retried with navigate()'s bounded busy policy
// (BUSY_RETRY, Retry-After); a final 5xx or any other non-2xx answer fails
// discovery, so a busy stack can never yield an empty, successful crawl.
async function discoveryFetch(url, { accept = "application/json", sleep: wait = sleep } = {}) {
  const where = new URL(url).pathname;
  for (let attempt = 1; ; attempt += 1) {
    const response = await fetch(url, { headers: { Accept: accept }, signal: AbortSignal.timeout(300_000) });
    if (response.ok) return response;
    const retryable = response.status >= 500 && response.status <= 599;
    if (!retryable || attempt >= BUSY_RETRY.attempts) {
      throw new Error(`GET ${where} answered ${response.status}${retryable ? ` after ${attempt} attempts` : ""}`);
    }
    await response.body?.cancel().catch(() => {});
    await wait(busyRetryWaitMs(response.headers.get("retry-after"), attempt));
  }
}

// Live targets from the stack itself. Throws (the crawl fails, nothing is
// crawled) when a discovery read fails, the main page lists no systems, or a
// requested system is not among them. `options.sleep` is for tests.
async function liveTargets(args, options = {}) {
  const getJson = async (url) => (await discoveryFetch(url, options)).json();
  const html = await (await discoveryFetch(`${args.ui}/`, { ...options, accept: "text/html" })).text();
  const select = /<select[^>]*id="system-select"[^>]*>([\s\S]*?)<\/select>/.exec(html);
  const systems = select ? [...select[1].matchAll(/<option value="([^"]+)"/g)].map((m) => m[1]) : [];
  if (!systems.length) throw new Error(`the main page lists no systems (${select ? "its system-select has no options" : "it has no system-select"})`);
  const requested = args.systems ? args.systems.filter(Boolean) : null;
  if (requested && !requested.length) throw new Error("--systems names no system");
  const missing = requested ? requested.filter((id) => !systems.includes(id)) : [];
  if (missing.length) throw new Error(`requested system${missing.length > 1 ? "s" : ""} not on the main page: ${missing.join(", ")}`);
  const chosen = requested ? systems.filter((id) => requested.includes(id)) : systems;
  const targets = [];
  for (const system of chosen) {
    const inventory = await getJson(`${args.ui}/api/inventory?system_id=${encodeURIComponent(system)}`);
    const snapshot = inventory.snapshot || inventory;
    // The page's load-time requests depend on the platform (Sol #1108).
    const platform = String(snapshot.selected_system_platform || "core").toLowerCase();
    // A storage-view error fails discovery too; it no longer drops this
    // system's view targets silently (PRRT_kwDOSAqK-M61Jv7a).
    const views = await getJson(`${args.ui}/api/storage-views?system_id=${encodeURIComponent(system)}`);
    // beta.7 QA: a view target's URL names no enclosure, so its page renders
    // (and app.js then sends) the system's default snapshot enclosure: this
    // discovery read's selected_enclosure_id (same route, same omitted key).
    const pageEnclosure = typeof snapshot.selected_enclosure_id === "string" && snapshot.selected_enclosure_id ? snapshot.selected_enclosure_id : null;
    const scopes = [
      ...(snapshot.enclosures || []).map((e) => ({ kind: "enc", id: e.id, query: `enclosure_id=${encodeURIComponent(e.id)}` })),
      // SVBIND: a view target records its view's own enclosure and source;
      // bindFor() binds the page enclosure and, for a snapshot view only, the
      // view's enclosure on its history reads.
      ...(views.views || []).filter((v) => v.enabled !== false && (v.render?.show_in_main_ui ?? true)).map((v) => ({
        kind: "view", id: v.id, query: `storage_view_id=${encodeURIComponent(v.id)}`,
        pageEnclosure, viewEnclosure: viewBoundEnclosure(v), viewSource: typeof v.source === "string" ? v.source : null,
      })),
    ];
    if (!scopes.length) scopes.push({ kind: "default", id: "default", query: "" });
    scopes.forEach((scope, index) => targets.push({
      page: "main", ready: "main", system, platform, scopeIndex: index, label: `${system}/main/${scope.kind}-${index}`,
      url: `${args.ui}/?system_id=${encodeURIComponent(system)}${scope.query ? `&${scope.query}` : ""}`,
      ...(scope.kind === "view" ? { pageEnclosure: scope.pageEnclosure, viewEnclosure: scope.viewEnclosure, viewSource: scope.viewSource } : {}),
    }));
    (snapshot.enclosures || [{ id: null }]).forEach((enclosure, index) => targets.push({
      page: "fabric", ready: "fabric", system, platform, scopeIndex: index, label: `${system}/fabric/enc-${index}`,
      url: `${args.ui}/sas-fabric?system_id=${encodeURIComponent(system)}${enclosure.id ? `&enclosure_id=${encodeURIComponent(enclosure.id)}` : ""}`,
    }));
  }
  if (args.history) targets.push({ page: "history", ready: "history", scopeIndex: 0, label: "history", url: `${args.history}/` });
  if (args.admin) targets.push({ page: "admin", ready: "admin", scopeIndex: 0, label: "admin", url: `${args.admin}/`, ...(requested ? { systems: chosen } : {}) });
  if (!targets.length) throw new Error("discovery produced no targets");
  return targets;
}

// Codex PRRT_kwDOSAqK-M61Jv7a: a live crawl that exercised nothing is a
// failure, never a success: no target, no state selected for any target
// (filters included; there is no deliberately empty selection), or, after the
// crawl (`records`), no state that ran (all not applicable or not allowed).
const NOT_EXECUTED = new Set(["not-applicable", "skipped"]);
function liveCoverageProblems({ plan, records } = {}) {
  if (!plan || !plan.length) return ["live discovery found no targets; nothing was crawled"];
  if (!plan.some((entry) => entry.states.length)) return [`no state selected for any of the ${plan.length} discovered targets (check --pages, --states, --scopes and --systems); nothing was crawled`];
  if (records && !records.some((record) => !NOT_EXECUTED.has(record.status))) return [`the live crawl executed no state (${records.length} not applicable or not allowed); nothing was exercised`];
  return [];
}

function fixtureTargets() {
  return [
    { page: "main", ready: "main", scopeIndex: 0, system: "fixture", variant: "write-sign-in", label: "fixture/main-write-sign-in", url: `${FIXTURE_ORIGINS["ui-write-sign-in"]}/` },
    { page: "fabric", ready: "fabric", scopeIndex: 0, system: "fixture", variant: "write-sign-in", label: "fixture/fabric-write-sign-in", url: `${FIXTURE_ORIGINS["ui-write-sign-in"]}/sas-fabric` },
    { page: "fabric", ready: "fabric", scopeIndex: 0, system: "fixture", variant: "fabric-topology", label: "fixture/fabric-topology", url: `${FIXTURE_ORIGINS["ui-fabric-topology"]}/sas-fabric` },
    { page: "main", ready: "main", scopeIndex: 0, system: "fixture", variant: "storage-views-error", label: "fixture/main-storage-views-error", url: `${FIXTURE_ORIGINS["ui-storage-views-error"]}/` },
    { page: "main", ready: "main", scopeIndex: 0, system: "fixture", platform: "quantastor", variant: "quantastor", label: "fixture/main-quantastor", url: `${FIXTURE_ORIGINS["ui-quantastor"]}/` },
    { page: "main", ready: "main", scopeIndex: 0, system: "fixture", variant: "dense-sleds", label: "fixture/main-dense-sleds", url: `${FIXTURE_ORIGINS["ui-dense-sleds"]}/` },
    { page: "main", ready: "main", scopeIndex: 0, system: "fixture", label: "fixture/main", url: `${FIXTURE_ORIGINS.ui}/` },
    // #1127: a saved storage view selected through the target URL, as
    // liveTargets() emits it (a later scope, so the `scope: "all"` states run).
    { page: "main", ready: "main", scopeIndex: 1, system: "fixture", label: "fixture/main-view-boot-doms", url: `${FIXTURE_ORIGINS.ui}/?system_id=demo-system&storage_view_id=boot-doms` },
    // Codex PRRT_kwDOSAqK-M61IUDz: a system whose FIRST scope is a storage
    // view with history (no enclosure options), so every main read state,
    // the heat-map rate metrics and timeline included, runs on the view.
    // Read states only: the write and identify states target fixture/main.
    { page: "main", ready: "main", scopeIndex: 0, system: "fixture", readOnly: true, label: "fixture/main-view-first-nvme", url: `${FIXTURE_ORIGINS.ui}/?system_id=demo-system&storage_view_id=nvme-carrier-x4` },
    { page: "fabric", ready: "fabric", scopeIndex: 0, system: "fixture", label: "fixture/fabric", url: `${FIXTURE_ORIGINS.ui}/sas-fabric` },
    { page: "history", ready: "history", scopeIndex: 0, label: "fixture/history", url: `${FIXTURE_ORIGINS.history}/` },
    { page: "admin", ready: "admin", scopeIndex: 0, label: "fixture/admin", url: `${FIXTURE_ORIGINS.admin}/` },
    { page: "admin", ready: "admin", scopeIndex: 0, variant: "kubernetes", label: "fixture/admin-kubernetes", url: `${FIXTURE_ORIGINS["admin-kubernetes"]}/` },
    { page: "admin", ready: "admin", scopeIndex: 0, variant: "unknown", label: "fixture/admin-unknown", url: `${FIXTURE_ORIGINS["admin-unknown"]}/` },
    { page: "offline", ready: "main", scopeIndex: 0, label: "fixture/offline", url: `${FIXTURE_ORIGINS.offline}/` },
  ];
}

function statesFor(target, states, args, used) {
  if (args.scopes === "first" && target.scopeIndex > 0) return [];
  if (args.scopes === "rest" && target.scopeIndex === 0) return [];
  return states.filter((state) => {
    if (state.page !== target.page) return false;
    if (target.scopeIndex > 0 && state.scope !== "all") return false;
    if (state.appliance_load && !args.fixture && !args.applianceLoad) return false;
    if ((state.variant || null) !== (target.variant || null)) return false;
    if (state.heavy) {
      if (!args.downloads || used.heavy) return false;
      used.heavy = true;
    }
    if (["app-write-revert", "led"].includes(state.safety)) {
      if (!args.fixture || !args.allow.includes(state.safety) || target.readOnly) return false;
      if (target.scopeIndex > 0) return false;
    }
    return true;
  });
}

function writeReceipt(outDir, receipt) {
  try {
    fs.mkdirSync(outDir, { recursive: true, mode: 0o700 });
    fs.writeFileSync(path.join(outDir, "receipt.json"), JSON.stringify({ ...receipt, at: new Date().toISOString() }, null, 1));
  } catch {
    // The exit status still carries the result.
  }
}

// A signal or a crash ends the run at once: there is nothing to undo.
function installExitReceipts(outDir) {
  const exit = (receipt, exitCode) => {
    writeReceipt(outDir, { ...receipt, exitCode });
    process.exit(exitCode);
  };
  for (const [signal, number] of [["SIGTERM", 15], ["SIGINT", 2], ["SIGHUP", 1]]) {
    process.on(signal, () => exit({ status: "interrupted", signal }, 128 + number));
  }
  const onFatal = (error) => exit({ status: "crashed", error: String(error && error.message ? error.message : error).replace(/wss?:\/\/\S+/g, "<cdp-url>").slice(0, 300) }, 1);
  process.on("uncaughtException", onFatal);
  process.on("unhandledRejection", onFatal);
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Refuse a live crawl whose inventory or route manifest is not current: an
// unclassified control or route is a hard failure (#1120).
function preflightProblems(inventory) {
  const problems = [];
  const report = controls.coverageReport(controls.scanSources(REPO_ROOT), inventory);
  for (const control of report.uncovered) problems.push(`unclassified control ${control.key} (${control.file}:${control.line})`);
  for (const key of report.stale) problems.push(`stale inventory key ${key}`);
  const manifest = routes.loadManifest();
  problems.push(...routes.checkManifest(routes.scanRoutes(REPO_ROOT, manifest), manifest));
  problems.push(...routes.checkScriptApiPaths(REPO_ROOT, controls.UI_SOURCES.scripts, manifest));
  // D-TNJ-20261109-CRAWLER-SWEEP: the generated read reach must match the page scripts.
  problems.push(...reachProblems(REPO_ROOT, { manifest }));
  return problems;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const outDir = path.resolve(args.out);
  if (args.merge) {
    const { summary, problems } = mergeReports(outDir, args.merge.map((dir) => path.resolve(dir)));
    console.log(JSON.stringify({ ...summary, problems }, null, 1));
    return EXIT[summary.safety] ?? EXIT["safety-failed"];
  }
  if (args.ledSweep || !args.fixture) {
    const found = leftovers({ ledLedger: args.ledLedger });
    // `ledCleanup` is what callers of --led-sweep read.
    const ledCleanup = { ok: !found.length, armed: found.length };
    const code = found.length ? EXIT["cleanup-uncertain"] : EXIT.ok;
    for (const line of found) console.error(line);
    if (args.ledSweep || found.length) {
      writeReceipt(outDir, { status: found.length ? "cleanup-uncertain" : "ok", stage: "leftovers", exitCode: code, ledCleanup, leftovers: found });
      if (!args.ledSweep) console.error("Nothing was crawled.");
      return code;
    }
  }
  installExitReceipts(outDir);
  return crawl(args, outDir);
}

async function crawl(args, outDir) {
  const inventory = loadInventory();
  const problems = validateInventory(inventory);
  if (problems.length) throw new Error(`inventory invalid:\n${problems.join("\n")}`);
  if (!args.fixture) {
    const preflight = preflightProblems(inventory);
    if (preflight.length) {
      writeReceipt(outDir, { status: "safety-failed", stage: "preflight", exitCode: EXIT["safety-failed"], failures: preflight });
      console.error(`refusing a live crawl:\n${preflight.join("\n")}`);
      return EXIT["safety-failed"];
    }
  }
  const widths = args.widths || inventory.widths[args.ci ? "ci" : args.tier || "release"];
  const states = selectStates(expandStates(inventory), { pages: args.pages, ciOnly: args.ci, ids: args.states, includeFixtureOnly: Boolean(args.fixture) });
  fs.mkdirSync(outDir, { recursive: true, mode: 0o700 });
  const fixture = args.fixture ? JSON.parse(fs.readFileSync(args.fixture, "utf8")) : null;
  const origins = fixture ? { ...FIXTURE_ORIGINS } : { ui: args.ui, history: args.history || null, admin: args.admin || null, offline: FIXTURE_ORIGINS.offline };
  const guard = new RequestGuard({ origins });
  const stats = { blocked: [], writes: [], routeErrors: [] };
  const cache = fixture ? null : new ReadCache();
  const offlinePages = {};
  const handler = fixture
    ? fixtureHandler(fixture)
    : null;
  // Live mode answers only the synthetic offline origin locally (downloaded
  // copies); everything else continues to the stack through the read cache.
  const liveOffline = async (route, info) => {
    if (info.service !== "offline") return false;
    const body = offlinePages[info.url.pathname];
    await (body ? route.fulfill({ contentType: "text/html; charset=utf-8", body }) : route.fulfill({ status: 404, body: "" }));
    return true;
  };
  const cdpUrl = process.env[args.cdpEnv] || "";
  const started = new Date().toISOString();
  // Targets and their states are settled before any browser starts. A live
  // discovery failure, or a plan with nothing to run, fails the crawl here
  // with a report and receipt (PRRT_kwDOSAqK-M61Jv7a).
  const used = {};
  const planFor = (targets) => targets.map((target) => ({ target, states: statesFor(target, states, args, used) }));
  let plan;
  if (fixture) {
    plan = planFor(fixtureTargets());
  } else {
    let problem = null;
    try {
      plan = planFor(await liveTargets(args));
      problem = liveCoverageProblems({ plan })[0] || null;
    } catch (error) {
      problem = `live target discovery failed: ${String(error && error.message ? error.message : error).split("\n")[0].slice(0, 300)}; nothing was crawled`;
    }
    if (problem) {
      const summary = writeReport(outDir, {
        meta: { mode: "live", label: args.label || null, started, finished: new Date().toISOString(), widths, allow: args.allow, remoteBrowser: Boolean(cdpUrl), stage: "discovery" },
        records: [], guardLog: guard.log, stats, problems: [problem],
      });
      const code = EXIT[summary.safety];
      writeReceipt(outDir, { status: summary.safety, stage: "discovery", exitCode: code, problems: [problem] });
      console.log(JSON.stringify(summary, null, 1));
      console.error(problem);
      return code;
    }
  }
  const browser = cdpUrl
    ? await chromium.connectOverCDP(cdpUrl, { timeout: 120_000 })
    : await chromium.launch({ channel: process.env.PLAYWRIGHT_BROWSER_CHANNEL || undefined, handleSIGINT: false, handleSIGTERM: false, handleSIGHUP: false });
  const runProblems = [];
  let crawler = null;
  let context = null;
  let routesHandle = null;
  browser.on("disconnected", () => {
    if (crawler && !crawler.finished) {
      crawler.aborted = "browser disconnected";
      runProblems.push("the browser disconnected during the crawl");
    }
  });
  try {
    context = await browser.newContext({ viewport: null, acceptDownloads: true, serviceWorkers: "block" });
    routesHandle = await installRoutes(context, {
      guard, origins, cache, stats,
      fixture: handler,
      local: handler ? null : liveOffline,
    });
    const axePath = (() => {
      try {
        return require.resolve("axe-core/axe.min.js");
      } catch {
        return null;
      }
    })();
    crawler = new Crawler({
      context, cdpFactory: (page) => context.newCDPSession(page), guard, inventory, outDir, widths,
      allow: args.allow, confirmPreview: Boolean(args.confirmPreview), downloads: Boolean(args.downloads),
      axeSource: args.axe && axePath ? fs.readFileSync(axePath, "utf8") : null,
      baselineDir: args.baseline ? path.resolve(args.baseline) : null, fixtureMode: Boolean(fixture), cache,
      paceMs: args.paceMs ?? (fixture ? 0 : 1500),
    });
    for (const { target, states: chosen } of plan) {
      if (chosen.length) await crawler.crawlTarget(target, chosen);
    }
    // Offline copies the crawl downloaded are crawled like the public demo.
    const downloads = crawler.records.flatMap((record) => record.downloads || []);
    downloads.forEach((file, index) => { offlinePages[`/copy-${index}`] = fs.readFileSync(path.join(outDir, file), "utf8"); });
    if (!fixture) {
      for (const [index] of downloads.entries()) {
        const target = { page: "offline", ready: "main", scopeIndex: 0, label: `offline/copy-${index}`, url: `${FIXTURE_ORIGINS.offline}/copy-${index}` };
        await crawler.crawlTarget(target, statesFor(target, states, args, used));
      }
    }
    if (crawler.aborted) runProblems.push(`crawl aborted: ${crawler.aborted}`);
    if (!fixture) runProblems.push(...liveCoverageProblems({ plan, records: crawler.records }));
  } catch (error) {
    runProblems.push(`crawl stopped: ${String(error && error.message ? error.message : error).replace(/wss?:\/\/\S+/g, "<cdp-url>").split("\n")[0].slice(0, 200)}`);
  } finally {
    if (crawler) crawler.finished = true;
    if (routesHandle) await routesHandle.drain();
    if (context) await context.close().catch(() => {});
    await browser.close().catch(() => {});
  }
  if (crawler) crawler.endFollowUp();
  // #1128: delayed follow-ups admitted inside a declared follow-up window.
  stats.followUps = crawler ? crawler.followUpAdmitted || [] : [];
  // Sol #1108: every request a page-load window admitted (a platform's startup refresh).
  stats.pageLoads = crawler ? crawler.loadAdmitted || [] : [];
  const summary = writeReport(outDir, {
    meta: {
      mode: fixture ? "fixture" : "live", label: args.label || null, started, finished: new Date().toISOString(), widths,
      allow: args.allow, remoteBrowser: Boolean(cdpUrl),
      cache: cache ? { hits: cache.hits, misses: cache.misses } : null,
    },
    records: crawler ? crawler.records : [],
    actuations: crawler ? crawler.actuations : [],
    guardLog: guard.log,
    stats,
    problems: runProblems,
  });
  const code = EXIT[summary.safety];
  writeReceipt(outDir, { status: summary.safety, exitCode: code, problems: runProblems });
  console.log(JSON.stringify(summary, null, 1));
  return code;
}

if (require.main === module) {
  main().then((code) => process.exit(code), (error) => {
    console.error(String(error && error.message ? error.message : error).replace(/wss?:\/\/\S+/g, "<cdp-url>"));
    process.exit(1);
  });
}

module.exports = { parseArgs, statesFor, fixtureTargets, liveTargets, liveCoverageProblems, discoveryFetch, preflightProblems, FIXTURE_ORIGINS };
