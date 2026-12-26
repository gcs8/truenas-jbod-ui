"use strict";

// UI coverage (#ui-coverage): every interactive control must be in the state
// inventory (qa/ui-states.json), every backend route in the reviewed route
// manifest (qa/ui-routes.json), and a representative subset of states is
// crawled on synthetic fixtures with the automatic layout, heat-map and
// contrast checks. The crawl also proves that each state only called routes
// its safety class allows, and that every inventoried control actually
// rendered somewhere. Complete production templates and assets; only HTTP and
// the data are synthetic. No stack, no appliance. See CONTRIBUTING.md, UI coverage.
// The primary crawl of every CI state on every fixture target is its own
// spec, qa/ui-coverage-primary-crawl.spec.js, so CI can run it on a separate
// browser leg (#1191). This file keeps the inventory, route and check-shape
// tests and the targeted crawl regressions.

const { test, expect } = require("@playwright/test");
const { execFileSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const controls = require("./ui-crawl/controls");
const { loadInventory, validateInventory, expandStates, checkObserved, readsFor, selectsBay } = require("./ui-crawl/inventory");
const routes = require("./ui-crawl/routes");
const reach = require("./ui-crawl/reach");
const { RequestGuard } = require("./ui-crawl/guard");
const { installRoutes, fixtureHandler } = require("./ui-crawl/transport");
const { Crawler, viewBoundEnclosure } = require("./ui-crawl/crawler");

const root = path.resolve(__dirname, "..");
const inventory = loadInventory();

test.use({ serviceWorkers: "block" });

// Every test here builds its own fixture, context and output folder, so the
// long crawls may run side by side when Playwright has more than one worker.
test.describe.configure({ mode: "parallel" });

test("every interactive control in the UI sources has an inventory entry", () => {
  expect(validateInventory(inventory)).toEqual([]);
  expect(controls.discoverUiSourceFiles(root), "a UI template or script is not scanned: add it to UI_SOURCES in qa/ui-crawl/controls.js")
    .toEqual([...controls.UI_SOURCES.templates, ...controls.UI_SOURCES.scripts].sort());
  const report = controls.coverageReport(controls.scanSources(root), inventory);
  const message = report.uncovered.length
    ? `These controls are not covered by qa/ui-states.json. Add each key to the \`covers\` list of the state that renders it `
      + `(or add a new state with its selector steps and safety class), or to \`ignored_controls\` with a reason. `
      + `See CONTRIBUTING.md, UI coverage.\n${controls.formatUncovered(report.uncovered)}`
    : "";
  expect(report.uncovered.length, message).toBe(0);
  expect(report.stale, "qa/ui-states.json names controls that no longer exist in the sources; remove them").toEqual([]);
});

test("every backend route has a reviewed safety class and every browser API call matches one", () => {
  const manifest = routes.loadManifest();
  expect(routes.discoverRouteFiles(root), "a Python file declares routes but is not in qa/ui-routes.json `sources`").toEqual(Object.keys(manifest.sources).sort());
  expect(routes.checkManifest(routes.scanRoutes(root, manifest), manifest), "Review the route's class in qa/ui-routes.json (see qa/ui-crawl/routes.js) and update its fingerprint").toEqual([]);
  expect(routes.checkScriptApiPaths(root, controls.UI_SOURCES.scripts, manifest)).toEqual([]);
  // D-TNJ-20261109-CRAWLER-SWEEP: plain reads are generated from the page scripts.
  expect(reach.reachProblems(root, { manifest }), "Review the page scripts' new reads, then run node scripts/generate_ui_read_reach.js").toEqual([]);
});

// A synthetic page with one instance of each defect shape the checks exist
// for, modelled on #1102 and #1103. Every check must report its case.
const DEFECTS_HTML = `<!doctype html><html><head><meta charset="utf-8"><style>
  body { margin: 0; font: 14px sans-serif; background: #111; color: #ddd; }
  .head { display: flex; width: 600px; } .head h2 { flex: 0 1 24px; min-width: 0; margin: 0; font-size: 22px; overflow-wrap: anywhere; }
  .head .controls { flex: 1 0 540px; }
  .row { display: grid; grid-template-columns: 200px 90px 220px 200px; width: 900px; gap: 8px; }
  .card { border: 1px solid #555; } .card dl { display: grid; grid-template-columns: 38px 1fr; margin: 0; }
  .card dt { overflow-wrap: anywhere; } .empty-col { grid-column: 4; }
  .wide { width: 2400px; height: 4px; }
  .over { position: relative; height: 40px; } .over button { position: absolute; top: 0; width: 120px; }
  .over button + button { left: 60px; }
  .trunc { display: block; width: 80px; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
  .slot-tile { display: inline-block; width: 90px; height: 60px; position: relative; background: #11161a; }
  .slot-tile span { display: block; color: rgb(149, 163, 179); }
  .value { display: block; width: 44px; font: 14px monospace; }
  .list { height: 40px; overflow: auto; } .list button { display: block; height: 30px; } .below { display: block; }
  .chassis-shell .slot-tile { display: block; }
  .chassis-shell .slot-tile::after { content: "\\2713"; position: absolute; top: 6px; right: 6px; width: 20px; height: 20px; border: 2px solid; }
  .chassis-shell .slot-number { position: absolute; top: 8px; right: 8px; }
</style></head><body>
  <div class="head"><h2 id="title">Demo Enclosure Title</h2><div class="controls"><button>Heat Map</button></div></div>
  <div class="row"><div class="card">HBA</div><div class="card"><dl><dt>Remote</dt><dd>01</dd><dt>Handle</dt><dd>0043</dd></dl></div><div class="card empty-col">EXPANDER</div></div>
  <div class="wide"></div>
  <div class="over"><button>First</button><button>Second</button></div>
  <span class="trunc">A long truncated label without a tooltip</span>
  <select id="heatmap-metric-select"><option selected>Temperature</option></select>
  <button class="slot-tile heatmap-active" style="--heatmap-rgb: 210, 74, 74; --heatmap-alpha: 0.75"><span class="slot-heatmap-value">37 C</span><span>pool-a</span></button>
  <button class="slot-tile heatmap-active" style="--heatmap-rgb: 47, 110, 187; --heatmap-alpha: 0.5"><span class="slot-heatmap-value">36 C</span><span>pool-a</span></button>
  <span class="value">+0.22 C</span>
  <div class="chassis-shell" data-chip-spot="corner"><div class="slot-tile" data-slot="7"><span class="slot-number">07</span></div></div>
  <div class="list"><button>Listed 1</button><button>Listed 2</button><button>Listed 3</button></div><button class="below">Below the list</button>
</body></html>`;

test("the layout and heat-map checks report each synthetic defect shape", async ({ page }) => {
  await page.route("**/*", (route) => route.fulfill({ contentType: "text/html; charset=utf-8", body: DEFECTS_HTML }));
  await page.setViewportSize({ width: 1600, height: 1000 });
  await page.goto("https://defects.synthetic.invalid/");
  const { pageChecks } = require("./ui-crawl/checks");
  const result = await page.evaluate(pageChecks, {});
  const types = new Set(result.findings.map((finding) => finding.type));
  for (const type of [
    "text-narrow-wrap", "text-mid-word-break", "empty-track-squeeze", "page-horizontal-overflow", "control-overlap",
    "text-truncated-no-tooltip", "heat-alarm-healthy-temp", "heat-small-range-spread", "heat-tile-contrast", "text-value-wrap",
    "state-chip-overlap",
  ]) {
    expect(types.has(type), `${type} not reported: ${JSON.stringify(result.findings.map((f) => [f.type, f.selector]))}`).toBe(true);
  }
  const midWord = result.findings.find((finding) => finding.type === "text-mid-word-break");
  expect(midWord.detail.word).toMatch(/Remote|Handle/);
  // #1145: "+0.22 C" on two lines.
  expect(result.findings.filter((finding) => finding.type === "text-value-wrap").map((finding) => finding.text)).toEqual(["+0.22 C"]);
  // #1150 / #1151: a bay's state chip (::after) painted over its number.
  expect(result.findings.filter((finding) => finding.type === "state-chip-overlap").map((finding) => finding.detail.covered))
    .toEqual([['span.slot-number "07"']]);
  // #1146: list items scrolled out of their own box are clipped there; only
  // the overlapping pair is an overlap, not the list against the button below.
  expect(result.findings.filter((finding) => finding.type === "control-overlap").map((finding) => `${finding.text} x ${finding.detail.other}`))
    .toEqual(["First x html > body > div.over > button"]);
});

// The app's own heat-map colour and band functions, loaded from app.js so the
// heat fixtures below use exactly the colours, bands and badge chips a real
// tile gets (applyHeatmapToTile), not hand-copied numbers.
function appHeatApi() {
  const source = ["app/static/app.js", "app/static/app_smart_formatters.js"].map((file) => fs.readFileSync(path.join(root, file), "utf8")).join("\n");
  const functionSource = (name) => {
    const start = source.indexOf(`function ${name}(`);
    if (start < 0) throw new Error(`app.js has no function ${name}`);
    let depth = 0;
    let quote = null;
    for (let index = source.indexOf("{", source.indexOf(")", start)); index < source.length; index += 1) {
      const character = source[index];
      if (quote) {
        if (character === "\\") index += 1;
        else if (character === quote) quote = null;
      } else if (character === "'" || character === "\"" || character === "`") quote = character;
      else if (character === "{") depth += 1;
      else if (character === "}" && --depth === 0) return source.slice(start, index + 1);
    }
    throw new Error(`app.js function ${name} has no complete body`);
  };
  const names = [
    "nullableMetricNumber", "heatmapTemperatureBandDefinitions", "heatmapTemperatureDefaultProfiles", "heatmapTemperatureProfileId",
    "heatmapTemperatureThresholdValue", "resolveHeatmapTemperatureThresholds", "heatmapTemperatureBand", "heatmapRelativeLuminance",
    "heatmapContrastRatio", "heatmapSurfaceRgb", "heatmapReadableTextRgb", "heatmapBadgeRgb",
  ];
  const sandbox = require("node:vm").createContext({});
  require("node:vm").runInContext(`${names.map(functionSource).join("\n")}\nthis.api = { ${names.join(", ")} };`, sandbox);
  return sandbox.api;
}

const HEAT_FINDINGS = ["heat-small-range-spread", "heat-band-colour-mismatch", "heat-tile-contrast", "heat-alarm-healthy-temp"];

function heatLegendHtml(api) {
  return `<ul id="heatmap-legend-bands" class="heatmap-legend-bands" aria-label="Temperature bands">${api.heatmapTemperatureBandDefinitions()
    .map((band) => `<li data-band="${band.id}"><span aria-hidden="true" style="--heatmap-band-rgb: ${band.rgb.join(", ")}"></span>${band.label}</li>`).join("")}</ul>`;
}

// A temperature-band tile exactly as applyHeatmapToTile() paints it.
function bandTileHtml(api, slot, value, extra = "", data = {}) {
  const band = api.heatmapTemperatureBand(value, api.resolveHeatmapTemperatureThresholds(data, {}));
  const surface = api.heatmapSurfaceRgb(band.rgb, band.alpha);
  const vars = {
    rgb: band.rgb, alpha: [band.alpha], "border-alpha": [0.9], "surface-rgb": surface,
    "text-rgb": api.heatmapReadableTextRgb(surface), "badge-rgb": api.heatmapBadgeRgb(surface),
  };
  const style = Object.entries(vars).map(([name, list]) => `--heatmap-${name}: ${Array.from(list).join(", ")}`).join("; ");
  return `<button class="slot-tile heatmap-active" data-slot="${slot}" data-heatmap-band="${band.id}" style="${style}">`
    + `<span class="slot-number">${String(slot).padStart(2, "0")}</span><span class="slot-device">sd${"abcdefgh"[slot]}</span>`
    + `<span class="slot-pool">pool-a</span>${extra}<span class="slot-heatmap-value">${Math.round(value)} C</span></button>`;
}

async function runChecksOn(page, html) {
  await page.route("**/*", (route) => route.fulfill({ contentType: "text/html; charset=utf-8", body: html }));
  await page.setViewportSize({ width: 1600, height: 1000 });
  await page.goto("https://heat.synthetic.invalid/");
  const { pageChecks } = require("./ui-crawl/checks");
  return page.evaluate(pageChecks, {});
}

test("a narrow range of a non-temperature metric is not a temperature alarm spread", async ({ page }) => {
  const { findings, heat } = await runChecksOn(page, DEFECTS_HTML.replace(
    "<option selected>Temperature</option>", "<option selected>Power-On Hours</option>",
  ).replace("37 C</span>", "101 hr</span>").replace("36 C</span>", "100 hr</span>"));
  expect(heat).toMatchObject({ active: 2, metric: "Power-On Hours", temperature: false });
  expect(findings.filter(({ type }) => type === "heat-small-range-spread")).toEqual([]);
});

test("valid band rendering passes: 49 C warm next to 50 C warning, and labels on their own painted chips", async ({ page }) => {
  const api = appHeatApi();
  // The fixture models Codex's two cases on the real HDD defaults.
  const thresholds = api.resolveHeatmapTemperatureThresholds({}, {});
  expect([49, 50].map((value) => api.heatmapTemperatureBand(value, thresholds).id)).toEqual(["warm", "warning"]);
  const warm = api.heatmapTemperatureBandDefinitions().find((band) => band.id === "warm");
  const warmSurface = api.heatmapSurfaceRgb(warm.rgb, warm.alpha);
  const badgeText = [244, 247, 251]; // .slot-heatmap-value colour #f4f7fb in style.css
  expect(api.heatmapContrastRatio(badgeText, warmSurface), "the badge text would fail on the bare warm surface").toBeLessThan(4.5);
  expect(api.heatmapContrastRatio(badgeText, api.heatmapBadgeRgb(warmSurface))).toBeGreaterThan(10.5);

  // The production stylesheet paints the chips (badge, number, device, pool).
  const css = fs.readFileSync(path.join(root, "app/static/style.css"), "utf8");
  // A semi-transparent chip: composited over the warm surface it is the badge colour.
  const translucent = `<span class="translucent-note" style="position: relative; z-index: 6; background: rgba(5, 8, 12, 0.62); color: #f4f7fb">note</span>`
    // A gradient chip like the boot-media cards: measured at each colour stop.
    + `<span class="gradient-note" style="position: relative; z-index: 6; background: radial-gradient(circle, rgba(76, 216, 164, 0.12), transparent 28%), linear-gradient(180deg, rgba(12, 36, 30, 0.96), rgba(9, 21, 19, 0.96)); color: #f4f7fb">boot</span>`;
  // Room for every label (bay height is the chassis view's business, not this check's).
  const html = `<!doctype html><html><head><meta charset="utf-8"><style>${css}</style><style>.slot-tile { height: auto; min-height: 220px; }</style></head><body>
    <select id="heatmap-metric-select"><option selected>Temperature</option></select>${heatLegendHtml(api)}
    <div class="slot-grid">${bandTileHtml(api, 1, 49, translucent)}${bandTileHtml(api, 2, 50)}</div></body></html>`;
  const result = await runChecksOn(page, html);
  const heatFindings = result.findings.filter((finding) => HEAT_FINDINGS.includes(finding.type));
  expect(heatFindings, JSON.stringify(heatFindings)).toEqual([]);
  expect(result.heat).toMatchObject({ active: 2, temperature: true, bands: { warm: 1, warning: 1 } });
  // Every label measured (number, device, pool, badge; plus two notes on bay 1), none skipped.
  expect(result.heat).toMatchObject({ contrastChecked: 10, contrastUnmeasured: 0 });
  expect(result.heat.minContrast).toBeGreaterThanOrEqual(4.5);
});

test("a drive's own low thresholds decide the alarm band: 32 C critical on 28/32 C limits is not a healthy-temperature alarm", async ({ page }) => {
  const api = appHeatApi();
  const lowLimits = { warning_temperature_c: 28, critical_temperature_c: 32 };
  expect(api.heatmapTemperatureBand(32, api.resolveHeatmapTemperatureThresholds(lowLimits, {})).id).toBe("critical");
  const css = fs.readFileSync(path.join(root, "app/static/style.css"), "utf8");
  const html = `<!doctype html><html><head><meta charset="utf-8"><style>${css}</style><style>.slot-tile { height: auto; min-height: 220px; }</style></head><body>
    <select id="heatmap-metric-select"><option selected>Temperature</option></select>${heatLegendHtml(api)}
    <div class="slot-grid">${bandTileHtml(api, 1, 32, "", lowLimits)}</div></body></html>`;
  const result = await runChecksOn(page, html);
  const heatFindings = result.findings.filter((finding) => HEAT_FINDINGS.includes(finding.type));
  expect(heatFindings, JSON.stringify(heatFindings)).toEqual([]);
  expect(result.heat).toMatchObject({ active: 1, temperature: true, bands: { critical: 1 } });
});

test("heat checks still flag same-band alarm spreads, band colour mismatches and low-contrast tile text", async ({ page }) => {
  const api = appHeatApi();
  const bands = Object.fromEntries(api.heatmapTemperatureBandDefinitions().map((band) => [band.id, band]));
  const red = [210, 74, 74];
  const redSurface = api.heatmapSurfaceRgb(red, 0.75);
  const translucentOverRed = api.heatmapSurfaceRgb([255, 255, 255], 0.1, redSurface);
  const tile = (slot, value, rgb, alpha, inner) => `<button class="slot-tile heatmap-active" data-slot="${slot}" data-heatmap-band="normal" `
    + `style="--heatmap-rgb: ${rgb.join(", ")}; --heatmap-alpha: ${alpha}"><span class="slot-heatmap-value">${value} C</span>${inner}</button>`;
  const html = `<!doctype html><html><head><meta charset="utf-8"><style>
    body { margin: 0; font: 14px sans-serif; background: #111; color: #ddd; }
    .slot-tile { display: inline-block; width: 120px; height: 90px; position: relative; background: #11161a; color: #f4f7fb; }
    .slot-tile span { display: block; }
    .slot-heatmap-value { background: rgb(23, 26, 30); color: #f4f7fb; }
  </style></head><body><select id="heatmap-metric-select"><option selected>Temperature</option></select>${heatLegendHtml(api)}
    ${tile(1, 36, red, 0.75, `<span class="bare" style="color: rgb(149, 163, 179)">pool-a</span><span class="veil" style="background: rgba(255, 255, 255, 0.1); color: rgb(149, 163, 179)">veil</span>`)}
    ${tile(2, 37, bands.normal.rgb, bands.normal.alpha, `<span class="own-chip" style="background: rgb(200, 200, 200); color: #f4f7fb">pool-b</span>`
      + `<span class="gradient-chip" style="background: linear-gradient(90deg, rgb(20, 20, 20), rgb(230, 230, 230)); color: #f4f7fb">grad</span>`
      + `<span class="image-chip" style="background: url(data:image/gif;base64,R0lGODlhAQABAAAAACw=) rgb(0, 0, 0); color: #f4f7fb">img</span>`)}
  </body></html>`;
  const result = await runChecksOn(page, html);
  const of = (type) => result.findings.filter((finding) => finding.type === type);
  const summary = JSON.stringify(result.findings.map((finding) => [finding.type, finding.selector, finding.detail]));
  // Two healthy disks 1 C apart, both in the normal band, one painted an alarm colour.
  expect(of("heat-small-range-spread").length, summary).toBe(1);
  expect(of("heat-small-range-spread")[0].detail).toMatchObject({ band: "normal", min: 36, max: 37 });
  expect(of("heat-band-colour-mismatch").map((finding) => finding.detail), summary).toEqual([
    { band: "normal", value: 36, rgb: red.join(","), expected: bands.normal.rgb.join(",") },
  ]);
  // A healthy (normal-band, HDD defaults) 36 C tile painted an alarm colour is
  // judged by its rendered band, not a fixed cutoff.
  expect(of("heat-alarm-healthy-temp").map((finding) => finding.detail), summary).toEqual([
    { band: "normal", value: 36, rgb: red.join(","), bandRgb: bands.normal.rgb.join(",") },
  ]);
  const contrast = Object.fromEntries(of("heat-tile-contrast").map((finding) => [finding.selector.split(" > ").pop(), finding.detail.background]));
  expect(contrast, summary).toEqual({
    "span.bare": redSurface.join(","), // no own background: the tile's heat surface
    "span.veil": translucentOverRed.join(","), // a semi-transparent layer composited over that surface
    "span.own-chip": "200,200,200", // its own opaque background
    "span.gradient-chip": "230,230,230", // a gradient's worst colour stop
  });
  // An image has no single colour: counted as unmeasured, never guessed.
  expect(result.heat.contrastUnmeasured).toBe(1);
});

// Codex #1108 (round 8): two request shapes the default fixture never sends.
//   - A main page whose batch SMART prefetch is still waiting (a long
//     APP_SMART_PREFETCH_DELAY_MS): selecting a bay sends that bay's own
//     GET /api/slots/{slot}/smart. Every read state that selects a bay
//     (derived from its steps) runs there, with the guard bound to the
//     fixture's system and enclosure, and must stay green.
//   - An admin QuantaStor HA system whose storage view binds an HA node:
//     loading it sends the candidate read with target_system_id.
test("bay selection before the SMART prefetch and HA candidate reads stay inside the declared, bound reads", async ({ browser }, testInfo) => {
  test.setTimeout(12 * 60_000);
  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "jbod-ui-r8-"));
  const fixturePath = path.join(tempDir, "fixture.json");
  execFileSync(process.env.PYTHON || "python3", ["scripts/build_ui_crawl_fixture.py", "--output", fixturePath], { cwd: root, stdio: "inherit" });
  const fixture = JSON.parse(fs.readFileSync(fixturePath, "utf8"));
  const origins = {
    assets: "https://synthetic.invalid",
    "ui-slow-prefetch": "https://ui-slow-prefetch.synthetic.invalid",
    "admin-quantastor-ha": "https://admin-quantastor-ha.synthetic.invalid",
  };
  const guard = new RequestGuard({ origins });
  const stats = { blocked: [], writes: [], routeErrors: [] };
  const context = await browser.newContext({ viewport: null, serviceWorkers: "block" });
  const routes = await installRoutes(context, { guard, origins, stats, fixture: fixtureHandler(fixture) });
  const crawler = new Crawler({
    context, cdpFactory: (page) => context.newCDPSession(page), guard, inventory, outDir: testInfo.outputPath("ui-crawl-r8"),
    widths: [inventory.widths.ci[0]], fixtureMode: true, settleMs: 300, log: (line) => process.stdout.write(`${line}\n`),
  });
  // Bound like a live target: the fixture's own system and enclosure.
  const scope = fixture.api["ui:/api/inventory"];
  const bind = { system_id: scope.selected_system_id, enclosure_id: scope.selected_enclosure_id };
  expect(bind.system_id && bind.enclosure_id, "the fixture inventory names its system and enclosure").toBeTruthy();
  crawler.bindFor = (target) => (target.page === "main" ? bind : { system_id: "synthetic-qs-ha" });
  const all = expandStates(inventory).filter((state) => !state.variant && !state.heavy && state.safety === "read");
  const selecting = all.filter((state) => state.page === "main" && selectsBay(inventory, state));
  const loading = all.filter((state) => state.page === "admin" && (state.read_requests || []).some((rule) => rule.path === "/api/admin/storage-views/candidates"));
  expect(selecting.length).toBeGreaterThan(8);
  expect(loading.length).toBeGreaterThan(4);
  try {
    await crawler.crawlTarget({ page: "main", ready: "main", label: "fixture/main-slow-smart-prefetch", url: `${origins["ui-slow-prefetch"]}/` }, selecting);
    await crawler.crawlTarget({ page: "admin", ready: "admin", label: "fixture/admin-quantastor-ha", url: `${origins["admin-quantastor-ha"]}/` }, loading);
  } finally {
    await routes.drain();
    await context.close();
    fs.rmSync(tempDir, { recursive: true, force: true });
  }
  const broken = crawler.records.filter((record) => !["done", "not-applicable"].includes(record.status));
  expect(broken.map((record) => `${record.target} ${record.state}: ${record.status} ${JSON.stringify(record.findings)}`)).toEqual([]);
  expect(stats.blocked, "a bay selection or HA candidate read the guard refused").toEqual([]);
  expect(stats.routeErrors).toEqual([]);

  // Selection really sent the per-slot read (the prefetch had not started).
  const slotSmart = "read GET /api/slots/{slot}/smart";
  const sent = selecting.filter((state) => (guard.observed.get(state.id) || new Map()).has(slotSmart)).map((state) => state.id);
  for (const id of ["main.select[healthy]", "main.history", "main.mapping.form", "main.heatmap.select"]) {
    expect(sent, `${id} did not send the per-slot SMART read on the slow-prefetch page`).toContain(id);
  }
  const byId = new Map(all.map((state) => [state.id, state]));
  const misclassified = [];
  for (const [stateId, seen] of guard.observed) {
    const state = byId.get(stateId);
    if (state) misclassified.push(...checkObserved(state, [...seen.keys()], readsFor(inventory, state, "*")));
  }
  expect(misclassified).toEqual([]);

  // Loading the HA system sent the candidate read with its HA target, admitted by the loading state.
  const haCandidates = guard.log.filter((entry) => entry.allowed && entry.path.startsWith("/api/admin/storage-views/candidates?") && /[?&]target_system_id=synthetic-qs-node-b(&|$)/.test(entry.path));
  expect(haCandidates.length, "no candidate read with target_system_id= was admitted on the HA fixture").toBeGreaterThan(0);
  for (const entry of haCandidates) expect(entry.path).toMatch(/[?&]system_id=synthetic-qs-ha(&|$)/);
});

// Codex PRRT_kwDOSAqK-M61IUDz / D-TNJ-20261109-CRAWLER-SWEEP: a system whose
// FIRST scope is a storage view with history. Every main read state runs on
// it (not only the `scope: "all"` ones), with the guard bound like a live
// target (system and storage view) and the reads it admits generated from
// app.js for the storage-view scope. The heat map's rate metrics and
// timeline read the view's history through /api/storage-views/{view_id}/history.
test("a storage view as the first scope: every main read state stays inside the generated, bound reads", async ({ browser }, testInfo) => {
  test.setTimeout(12 * 60_000);
  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "jbod-ui-r9-"));
  const fixturePath = path.join(tempDir, "fixture.json");
  execFileSync(process.env.PYTHON || "python3", ["scripts/build_ui_crawl_fixture.py", "--output", fixturePath], { cwd: root, stdio: "inherit" });
  const fixture = JSON.parse(fs.readFileSync(fixturePath, "utf8"));
  const origins = { ui: "https://ui.synthetic.invalid", assets: "https://synthetic.invalid" };
  const guard = new RequestGuard({ origins });
  const stats = { blocked: [], writes: [], routeErrors: [] };
  const context = await browser.newContext({ viewport: null, serviceWorkers: "block" });
  const routesHandle = await installRoutes(context, { guard, origins, stats, fixture: fixtureHandler(fixture) });
  const crawler = new Crawler({
    context, cdpFactory: (page) => context.newCDPSession(page), guard, inventory, outDir: testInfo.outputPath("ui-crawl-r9"),
    widths: [inventory.widths.ci[0]], fixtureMode: true, settleMs: 300, log: (line) => process.stdout.write(`${line}\n`),
  });
  // SVBIND: what the guard admitted, to check the enclosure each request named.
  const admittedPaths = [];
  const admitOne = guard.admit.bind(guard);
  guard.admit = (request) => {
    const verdict = admitOne(request);
    if (verdict.allowed) admittedPaths.push(verdict.path);
    return verdict;
  };
  const system = fixture.api["ui:/api/inventory"].selected_system_id;
  const view = "nvme-carrier-x4";
  expect(fixture.api[`ui:/api/storage-views/${view}/history`], "the fixture serves the view's heat-map history").toBeTruthy();
  // Bound like a live view target, by the live bindFor: its system, its
  // storage view and the enclosure that view is bound to (its runtime
  // backing enclosure, as liveTargets() records it; D-TNJ-20261109-CRAWLER-SVBIND).
  const viewRuntime = (fixture.api["ui:/api/storage-views"].views || []).find((entry) => entry.id === view);
  const viewEnclosure = viewBoundEnclosure(viewRuntime);
  expect(viewEnclosure, "the fixture view names its backing enclosure").toBeTruthy();
  // beta.7 QA: the page's own enclosure, as liveTargets() records it (here the view's too).
  const pageEnclosure = fixture.api["ui:/api/inventory"].selected_enclosure_id;
  expect(pageEnclosure).toBe(viewEnclosure);
  const liveBindFor = (target) => Crawler.prototype.bindFor.call({ fixtureMode: false }, target);
  crawler.bindFor = liveBindFor;
  const target = { page: "main", ready: "main", scopeIndex: 0, system, pageEnclosure, viewEnclosure, viewSource: viewRuntime.source, label: "fixture/main-view-first", url: `${origins.ui}/?system_id=${system}&storage_view_id=${view}` };
  expect(liveBindFor(target)).toEqual({ system_id: system, enclosure_id: viewEnclosure, storage_view_id: view, optional: ["enclosure_id"] });
  expect(crawler.scopeFor(target)).toBe("storage-view");
  const states = expandStates(inventory).filter((state) => state.page === "main" && !state.variant && !state.heavy && state.safety === "read" && !state.appliance_load);
  for (const id of ["main.heatmap.metric", "main.heatmap.timeline", "main.history", "main.select[healthy]"]) expect(states.map((state) => state.id)).toContain(id);
  try {
    await crawler.crawlTarget(target, states);
  } finally {
    await routesHandle.drain();
    await context.close();
    fs.rmSync(tempDir, { recursive: true, force: true });
  }
  const broken = crawler.records.filter((record) => !["done", "not-applicable"].includes(record.status));
  expect(broken.map((record) => `${record.target} ${record.state}: ${record.status} ${JSON.stringify(record.findings)}`)).toEqual([]);
  expect(stats.blocked, "a legitimate read on the storage-view target the guard refused").toEqual([]);
  expect(stats.routeErrors).toEqual([]);
  const viewHistory = "read GET /api/storage-views/{view_id}/history";
  const sentBy = [...guard.observed].filter(([, seen]) => seen.has(viewHistory)).map(([stateId]) => stateId);
  for (const base of ["main.heatmap.metric", "main.heatmap.timeline"]) {
    expect(sentBy.some((id) => id.startsWith(base)), `${base} did not read the view's heat-map history`).toBe(true);
  }
  // Each admitted view read named the target's view and system.
  const viewReads = guard.log.filter((entry) => entry.allowed && /^\/api\/storage-views\/[^/]+\//.test(entry.path));
  for (const entry of viewReads) {
    expect(entry.path.startsWith(`/api/storage-views/${view}/`), entry.path).toBe(true);
    expect(entry.path).toMatch(new RegExp(`[?&]system_id=${system}(&|$)`));
  }
  // SVBIND: every admitted request that named an enclosure named the view's
  // own, and the page's reads did name it (the bound path ran).
  const named = admittedPaths.filter((entry) => new URLSearchParams(entry.split("?")[1] || "").has("enclosure_id"));
  expect(named.length, "no admitted request named the view's enclosure").toBeGreaterThan(0);
  for (const entry of named) {
    for (const value of new URLSearchParams(entry.split("?")[1] || "").getAll("enclosure_id")) expect(value, entry).toBe(viewEnclosure);
  }
  const byId = new Map(states.map((state) => [state.id, state]));
  const misclassified = [];
  for (const [stateId, seen] of guard.observed) {
    const state = byId.get(stateId) || byId.get(stateId.replace(/\{[^}]*\}$/, ""));
    if (state) misclassified.push(...checkObserved(state, [...seen.keys()], readsFor(inventory, state, "storage-view")));
  }
  expect(misclassified).toEqual([]);
});

// beta.7 QA (QuantaStor HA saved view): a view whose runtime backing
// enclosure is the HA partner node's while its page loads the system's
// default enclosure. A live crawl bound the view target to the backing
// enclosure and refused every read the page sent (GET /api/inventory,
// GET /api/storage-views, POST /api/slots/smart-batch, all carrying the
// page's enclosure). Bound by the live bindFor exactly as liveTargets()
// records the target, the page's reads pass, every admitted enclosure is the
// page's own, and a foreign or partner enclosure is still refused.
test("a saved view backed by another enclosure (QuantaStor HA partner) stays inside the page's own enclosure binding", async ({ browser }, testInfo) => {
  test.setTimeout(12 * 60_000);
  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "jbod-ui-ha-"));
  const fixturePath = path.join(tempDir, "fixture.json");
  execFileSync(process.env.PYTHON || "python3", ["scripts/build_ui_crawl_fixture.py", "--output", fixturePath], { cwd: root, stdio: "inherit" });
  const fixture = JSON.parse(fs.readFileSync(fixturePath, "utf8"));
  const origins = { "ui-ha-view": "https://ui-ha-view.synthetic.invalid", assets: "https://synthetic.invalid" };
  const guard = new RequestGuard({ origins });
  const stats = { blocked: [], writes: [], routeErrors: [] };
  const context = await browser.newContext({ viewport: null, serviceWorkers: "block" });
  const routesHandle = await installRoutes(context, { guard, origins, stats, fixture: fixtureHandler(fixture) });
  const crawler = new Crawler({
    context, cdpFactory: (page) => context.newCDPSession(page), guard, inventory, outDir: testInfo.outputPath("ui-crawl-ha-view"),
    widths: [inventory.widths.ci[0]], fixtureMode: true, settleMs: 300, log: (line) => process.stdout.write(`${line}\n`),
  });
  const admittedPaths = [];
  const admitOne = guard.admit.bind(guard);
  guard.admit = (request) => {
    const verdict = admitOne(request);
    if (verdict.allowed) admittedPaths.push(verdict.path);
    return verdict;
  };
  const system = fixture.api["ui:/api/inventory"].selected_system_id;
  const pageEnclosure = fixture.api["ui:/api/inventory"].selected_enclosure_id;
  const view = "nvme-carrier-x4";
  const viewRuntime = (fixture.api["ui-ha-view:/api/storage-views"].views || []).find((entry) => entry.id === view);
  const viewEnclosure = viewBoundEnclosure(viewRuntime);
  expect(viewRuntime.source).toBe("inventory_binding");
  expect(viewEnclosure && viewEnclosure !== pageEnclosure, "the fixture view is backed by another enclosure than the page's").toBe(true);
  const liveBindFor = (target) => Crawler.prototype.bindFor.call({ fixtureMode: false }, target);
  crawler.bindFor = liveBindFor;
  // As liveTargets() emits a later view scope of the system.
  const target = { page: "main", ready: "main", scopeIndex: 1, system, pageEnclosure, viewEnclosure, viewSource: viewRuntime.source, label: "fixture/main-ha-view", url: `${origins["ui-ha-view"]}/?system_id=${system}&storage_view_id=${view}` };
  expect(liveBindFor(target)).toEqual({ system_id: system, enclosure_id: pageEnclosure, storage_view_id: view, optional: ["enclosure_id"] });
  const all = expandStates(inventory).filter((state) => state.page === "main" && !state.variant && !state.heavy && state.safety === "read" && !state.appliance_load);
  // What a live crawl runs on a later scope, plus a bay selection and history reads on the view.
  const states = all.filter((state) => state.scope === "all" || ["main.select[healthy]", "main.history", "main.heatmap.metric"].includes(state.id));
  expect(states.map((state) => state.id)).toEqual(expect.arrayContaining(["main.default", "main.heatmap", "main.heatmap.temperature", "main.select[healthy]", "main.history"]));
  try {
    await crawler.crawlTarget(target, states);
  } finally {
    await routesHandle.drain();
    await context.close();
    fs.rmSync(tempDir, { recursive: true, force: true });
  }
  const broken = crawler.records.filter((record) => !["done", "not-applicable"].includes(record.status));
  expect(broken.map((record) => `${record.target} ${record.state}: ${record.status} ${JSON.stringify(record.findings)}`)).toEqual([]);
  expect(stats.blocked, "a read the HA view's page sent was refused").toEqual([]);
  expect(stats.routeErrors).toEqual([]);
  expect(crawler.records.filter((record) => record.status === "done").map((record) => record.state)).toEqual(expect.arrayContaining(["main.default", "main.heatmap", "main.heatmap.temperature"]));
  // Every admitted enclosure was the page's own; the page did send it.
  const named = admittedPaths.filter((entry) => new URLSearchParams(entry.split("?")[1] || "").has("enclosure_id"));
  expect(named.length, "no admitted request named the page's enclosure").toBeGreaterThan(0);
  for (const entry of named) {
    for (const value of new URLSearchParams(entry.split("?")[1] || "").getAll("enclosure_id")) expect(value, entry).toBe(pageEnclosure);
  }
  for (const route of ["/api/storage-views?", "/api/slots/smart-batch?"]) {
    expect(named.some((entry) => entry.startsWith(route)), `the page sent no ${route} read with its enclosure`).toBe(true);
  }
  // Still refused with the last state's binding: a foreign enclosure, the
  // partner's (never sent by this page), an empty one, another system.
  const ui = origins["ui-ha-view"];
  for (const query of [`system_id=${system}&enclosure_id=synthetic-foreign-enclosure`, `system_id=${system}&enclosure_id=${viewEnclosure}`, `system_id=${system}&enclosure_id=`, `system_id=synthetic-other-system&enclosure_id=${pageEnclosure}`]) {
    for (const route of ["/api/inventory", "/api/storage-views"]) {
      expect(admitOne({ method: "GET", url: `${ui}${route}?${query}` }).allowed, `${route}?${query}`).toBe(false);
    }
  }
});

// #1143: the disk-sync preview on a page that renders its button disabled
// (SSH off, as on the default fixture and the beta.7 CORE twin; or writes
// off: the write sign-in variant) is not-applicable before anything is
// pressed. Where the button is enabled (SSH configured) the preview still
// runs: the confirmation is shown and dismissed and nothing is sent.
test("a forbidden preview whose control is disabled is not-applicable; an enabled one still previews and sends nothing", async ({ browser }, testInfo) => {
  test.setTimeout(6 * 60_000);
  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "jbod-ui-1143-"));
  const fixturePath = path.join(tempDir, "fixture.json");
  execFileSync(process.env.PYTHON || "python3", ["scripts/build_ui_crawl_fixture.py", "--output", fixturePath], { cwd: root, stdio: "inherit" });
  const fixture = JSON.parse(fs.readFileSync(fixturePath, "utf8"));
  const origins = {
    ui: "https://ui.synthetic.invalid", "ui-write-sign-in": "https://ui-write-sign-in.synthetic.invalid", "ui-ssh": "https://ui-ssh.synthetic.invalid",
    assets: "https://synthetic.invalid",
  };
  const guard = new RequestGuard({ origins });
  const stats = { blocked: [], writes: [], routeErrors: [] };
  const context = await browser.newContext({ viewport: null, serviceWorkers: "block" });
  const routesHandle = await installRoutes(context, { guard, origins, stats, fixture: fixtureHandler(fixture) });
  const crawler = new Crawler({
    context, cdpFactory: (page) => context.newCDPSession(page), guard, inventory, outDir: testInfo.outputPath("ui-crawl-1143"),
    widths: [inventory.widths.ci[0]], fixtureMode: true, settleMs: 300, confirmPreview: true, log: (line) => process.stdout.write(`${line}\n`),
  });
  const state = expandStates(inventory).find((entry) => entry.id === "main.disk-sync");
  expect(state.requires_enabled).toBe(true);
  const disabled = [];
  let enabled;
  try {
    await crawler.openPage();
    disabled.push(await crawler.crawlState({ page: "main", ready: "main", label: "fixture/main", url: `${origins.ui}/` }, state));
    disabled.push(await crawler.crawlState({ page: "main", ready: "main", label: "fixture/main-write-sign-in", url: `${origins["ui-write-sign-in"]}/` }, state));
    expect(crawler.actuations.length, "a not-applicable preview is no actuation").toBe(0);
    enabled = await crawler.crawlState({ page: "main", ready: "main", label: "fixture/main-ssh", url: `${origins["ui-ssh"]}/` }, state);
  } finally {
    await routesHandle.drain();
    await context.close();
    fs.rmSync(tempDir, { recursive: true, force: true });
  }
  for (const record of disabled) {
    expect(record.status, JSON.stringify(record)).toBe("not-applicable");
    expect(record.reason).toBe(`requires ${state.requires} enabled; it is disabled here`);
  }
  expect(enabled.status, JSON.stringify(enabled)).toBe("previewed");
  expect(enabled.outcome.dialogs).toBeGreaterThan(0);
  expect(crawler.actuations.map((entry) => entry.status)).toEqual(["previewed"]);
  expect(stats.writes, "nothing was written").toEqual([]);
  expect(stats.blocked, "nothing was sent that needed admission").toEqual([]);
});

// #1120: the states no other browser test crawls: lights, writes, refreshes and
// the two Storage Fabric selections. Their safety class is typed by hand, so
// run them on the fixture (the only place where a light or a write is possible)
// and compare the class with the routes the page really called.
test("states outside the CI crawl call only what their safety class allows, and undo what they change", async ({ browser }, testInfo) => {
  test.setTimeout(6 * 60_000);
  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "jbod-ui-1120-"));
  const fixturePath = path.join(tempDir, "fixture.json");
  execFileSync(process.env.PYTHON || "python3", ["scripts/build_ui_crawl_fixture.py", "--output", fixturePath], { cwd: root, stdio: "inherit" });
  const fixture = JSON.parse(fs.readFileSync(fixturePath, "utf8"));
  const origins = { ui: "https://ui.synthetic.invalid", assets: "https://synthetic.invalid" };
  const guard = new RequestGuard({ origins });
  const stats = { blocked: [], writes: [], routeErrors: [] };
  const context = await browser.newContext({ viewport: null, serviceWorkers: "block" });
  const routesHandle = await installRoutes(context, { guard, origins, stats, fixture: fixtureHandler(fixture) });
  const crawler = new Crawler({
    context, cdpFactory: (page) => context.newCDPSession(page), guard, inventory, outDir: testInfo.outputPath("ui-crawl-1120"),
    widths: [inventory.widths.ci[0]], fixtureMode: true, settleMs: 300, allow: ["app-write-revert", "led"], log: (line) => process.stdout.write(`${line}\n`),
  });
  const states = expandStates(inventory).filter((state) => !state.ci && !state.heavy && (state.steps || []).length
    && (["app-write-revert", "led"].includes(state.safety) || (state.safety === "read" && (state.appliance_load || state.page === "fabric"))));
  expect(states.map((state) => state.id)).toEqual(expect.arrayContaining(["main.led", "main.mapping.notes", "main.rename.save", "main.refresh-now", "fabric.refresh"]));
  try {
    for (const [page, url] of [["main", `${origins.ui}/`], ["fabric", `${origins.ui}/sas-fabric`]]) {
      await crawler.crawlTarget({ page, ready: page, label: `fixture/${page}`, url }, states.filter((state) => state.page === page));
    }
  } finally {
    await routesHandle.drain();
    await context.close();
    fs.rmSync(tempDir, { recursive: true, force: true });
  }
  expect(crawler.records.map((record) => `${record.state}: ${record.status}`)).toEqual(states.map((state) => `${state.id}: done`));
  expect(stats.blocked).toEqual([]);
  expect(stats.routeErrors).toEqual([]);
  const misclassified = states.flatMap((state) => checkObserved(state, [...(guard.observed.get(state.id) || new Map()).keys()], readsFor(inventory, state, "*")));
  expect(misclassified).toEqual([]);
  const changed = crawler.actuations.filter((entry) => entry.reverted && entry.verified).map((entry) => entry.state).sort();
  expect(changed).toEqual(["main.led", "main.mapping.notes", "main.rename.save"]);
  expect(stats.writes.length, "each of the three changes and its undo").toBe(6);
});
