"use strict";

// UI coverage crawler engine (#ui-coverage).
//
// For each target page (a URL for one page of one system/scope) and each
// inventory state: open a fresh document, run the state through the
// actuation runner, then for every width resize the same document, run the
// layout/heat/contrast checks, and capture a full-page PNG plus native
// resolution tiles. Results go to findings.json and index.html (report.js).

const fs = require("node:fs");
const path = require("node:path");
const { runState } = require("./actuation");
const { CrawlDriver, NotApplicable, navigate } = require("./driver");
const { pageChecks, axeFindings } = require("./checks");
const { readsFor, loadRequestsFor, selectsSystemAttribute } = require("./inventory");
const { scopeKindFor } = require("./reach");
const png = require("./png");

const REQUEST_SETTLE_MS = 30_000;
const REQUEST_QUIET_MS = 150;
const FRAME_WAIT_MS = 30_000;

const READY = {
  async main(page, timeout = 240_000) {
    await page.waitForFunction(() => {
      const grid = document.getElementById("slot-grid");
      return grid && grid.getAttribute("aria-busy") !== "true" && grid.querySelectorAll(".slot-tile[data-slot]").length > 0;
    }, null, { timeout, polling: 500 });
    const toggle = page.locator("#auto-refresh-toggle");
    if ((await toggle.count()) && (await toggle.isVisible()) && (await toggle.isChecked())) await toggle.uncheck();
  },
  async fabric(page, timeout = 240_000) {
    await page.waitForFunction(() => {
      const map = document.getElementById("fabric-map-panel");
      return map && map.children.length > 0;
    }, null, { timeout, polling: 500 });
  },
  async history(page) {
    await page.waitForLoadState("domcontentloaded");
  },
  async admin(page, timeout = 60_000) {
    await page.waitForFunction(() => document.querySelector("[data-admin-view-button]"), null, { timeout: 60_000 });
    await page.waitForTimeout(500);
  },
};

// Inventory control keys -> what to look for in the DOM (visibility audit).
function keySpec(key) {
  let m;
  if ((m = /^#([\w-]+)$/.exec(key))) return { key, css: `[id="${m[1]}"]` };
  if ((m = /^\[([\w-]+)=([^\]]+)\]$/.exec(key))) return { key, css: `[${m[1]}="${m[2]}"]` };
  if ((m = /^\[([\w-]+)\]$/.exec(key))) return { key, css: `[${m[1]}]` };
  if ((m = /^\.([\w-]+)$/.exec(key))) return { key, css: `.${m[1]}` };
  if ((m = /^(\w+)"([^"]*)"@(.*)$/.exec(key))) {
    const scope = m[3].startsWith("#") ? `[id="${m[3].slice(1)}"] ` : "";
    return { key, css: `${scope}${m[1]}`, text: m[2] };
  }
  return { key, css: null };
}

// Runs in the page: which keys have a visible element right now. A control
// hidden by design (a file input) counts when its label or an element that
// names it in aria-controls/for is visible.
function renderedKeys(specs) {
  const visible = (node) => {
    if (!node || !node.getClientRects || node.getClientRects().length === 0) return false;
    const style = getComputedStyle(node);
    return style.visibility !== "hidden" && style.display !== "none";
  };
  const textOf = (node) => [node.innerText, node.value, node.getAttribute("aria-label"), node.getAttribute("type"), node.textContent]
    .filter((v) => typeof v === "string").join(" ");
  const out = [];
  for (const spec of specs) {
    if (!spec.css) continue;
    let nodes = [];
    try {
      nodes = Array.from(document.querySelectorAll(spec.css));
    } catch {
      continue;
    }
    const hit = nodes.some((node) => {
      if (spec.text && !textOf(node).includes(spec.text)) return false;
      if (visible(node)) return true;
      if (node.tagName === "DIALOG" || node.tagName === "DETAILS") return false;
      return Boolean(node.id) && Array.from(document.querySelectorAll(`label[for="${node.id}"]`)).some(visible);
    });
    if (hit) out.push(spec.key);
  }
  return out;
}

function requestName(request) {
  return `${request.method()} ${new URL(request.url()).pathname}`;
}

function safeName(value) {
  return String(value).replace(/[^A-Za-z0-9._-]+/g, "_").slice(0, 120);
}

class Crawler {
  constructor({
    context, cdpFactory, guard, inventory, outDir, widths, allow = [], confirmPreview = false, axeSource = null,
    axeWidths = null, tileSize = [1280, 720], baselineDir = null, budgets = {}, checkOptions = {}, fixtureMode = false,
    downloads = false, cache = null, log = console.log, settleMs = 700, paceMs = 0, ledger = null, writeSystem = null, writeRecovery = null,
    renderAudit = false, awaitRequests = false, signal = null,
  }) {
    Object.assign(this, { context, cdpFactory, guard, inventory, outDir, widths, allow, confirmPreview, axeSource, tileSize, baselineDir, checkOptions, fixtureMode, cache, log, settleMs, paceMs, ledger, writeSystem, writeRecovery, awaitRequests });
    this.aborted = null;
    this.signal = signal;
    const keys = new Set();
    for (const state of inventory.states || []) for (const key of state.covers || []) keys.add(key);
    this.auditSpecs = renderAudit ? [...keys].sort().map(keySpec) : null;
    this.lastLoad = 0;
    this.readyTimeoutMs = fixtureMode ? 30_000 : 240_000;
    this.axeWidths = axeWidths || [widths[0]];
    this.budgets = { readyMs: 15_000, requestMs: 20_000, ...budgets };
    this.downloadDir = downloads ? path.join(outDir, "downloads") : null;
    this.records = [];
    this.actuations = [];
    this.document = null;
    fs.mkdirSync(outDir, { recursive: true });
    if (this.downloadDir) fs.mkdirSync(this.downloadDir, { recursive: true });
  }

  debug(message) {
    if (process.env.UI_CRAWL_DEBUG) this.log(`  [debug] ${message}`);
  }

  async openPage() {
    const page = await this.context.newPage();
    page.setDefaultTimeout(60_000);
    // Request objects outlive their documents. Never consult the current
    // state when handling their response or terminal events.
    const owners = new WeakMap();
    const finish = (request) => {
      const owner = owners.get(request);
      if (owner?.pending.delete(request) && !owner.pending.size) owner.onPendingChange?.();
      return owner;
    };
    page.on("framenavigated", (frame) => {
      if (this.navigation && frame === page.mainFrame()) this.document = this.navigation;
    });
    page.on("console", (message) => {
      if (message.type() !== "error") return;
      // In fixture mode a missing synthetic answer is a fixture gap, not a product error.
      if (this.fixtureMode && /Failed to load resource: the server responded with a status of 404/.test(message.text())) return;
      // Requests the guard aborted are recorded by the guard, not as console errors.
      if (/net::ERR_BLOCKED_BY_CLIENT/.test(message.text())) return;
      this.documentFinding(this.document, "console-error", "error", message.text());
    });
    page.on("pageerror", (error) => this.documentFinding(this.document, "page-error", "error", error.message));
    page.on("request", (request) => {
      let owner = owners.get(request.redirectedFrom?.());
      if (!owner && this.navigation && request.isNavigationRequest?.()) {
        // A navigation request may precede its frame. That frame's request
        // still belongs to this state even if Playwright cannot resolve it.
        let frame;
        try { frame = request.frame(); } catch { /* not yet available */ }
        if (!frame || frame === page.mainFrame()) owner = this.navigation;
      }
      owner ||= this.document;
      if (!owner) return; // the crawler's blank page has no state
      owners.set(request, owner);
      owner.pending.add(request);
      owner.needsQuiet = true;
      if (owner.pending.size === 1) owner.onPendingChange?.();
    });
    page.on("requestfailed", (request) => {
      const owner = finish(request);
      const failure = request.failure()?.errorText || "failed";
      if (/ERR_BLOCKED_BY_CLIENT|blockedbyclient/i.test(failure)) return; // recorded by the guard
      // History can start another poll after the quiet interval, while navigation
      // retires its document. A poll that missed settlement is still a failure.
      if (owner?.retiring && !owner.timedOut && owner.record.page === "history" && failure === "net::ERR_ABORTED"
          && request.method() === "GET" && request.resourceType() === "fetch" && !request.redirectedFrom?.()) {
        const url = new URL(request.url());
        if (this.guard.serviceFor(url) === "history" && url.href === `${url.origin}/healthz`) return;
      }
      const retirementAbort = owner?.retiring && owner.timedOut?.has(request) && /ERR_ABORTED/.test(failure);
      this.documentFinding(owner, "request-failed", "error", `${requestName(request)} ${failure}`,
        retirementAbort ? { during: "document-retirement" } : undefined);
    });
    page.on("requestfinished", (request) => {
      const owner = finish(request);
      const elapsed = request.timing().responseEnd;
      if (elapsed > this.budgets.requestMs) {
        this.documentFinding(owner, "slow-request", "warn", requestName(request), { ms: Math.round(elapsed), budgetMs: this.budgets.requestMs });
      }
    });
    page.on("response", (response) => {
      if (response.status() < 400) return;
      const url = new URL(response.url());
      const type = this.fixtureMode && response.status() === 404 && url.pathname.startsWith("/api/") ? "fixture-gap" : "http-error";
      this.documentFinding(owners.get(response.request()), type, type === "fixture-gap" ? "info" : "error", `${response.status()} ${response.request().method()} ${url.pathname}`);
    });
    this.page = page;
    this.cdp = await this.cdpFactory(page);
    return page;
  }

  async setWidth(width, height = 1000) {
    await this.cdp.send("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 1, mobile: false });
    await this.page.waitForFunction(([w, h]) => window.innerWidth === w && window.innerHeight === h, [width, height], { timeout: 20_000, polling: 200 });
    await this.page.waitForTimeout(this.settleMs);
    await this.painted();
  }

  // Pages put off rendering to the next animation frame (Admin's storage
  // views, the heat map), and a busy machine can hold frames back for
  // seconds. After two frames, whatever was asked for before has been drawn.
  async painted() {
    let timer;
    const late = new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(`the page drew no frame within ${FRAME_WAIT_MS} ms`)), FRAME_WAIT_MS);
    });
    const frames = this.page.evaluate(() => new Promise((resolve) => {
      requestAnimationFrame(() => requestAnimationFrame(() => resolve(true)));
    }));
    try {
      await Promise.race([frames, late]);
    } finally {
      clearTimeout(timer);
      frames.catch(() => {}); // the page may close after a late frame was reported
    }
  }

  // Before a state is read or checked: what it asked for is drawn. With
  // `awaitRequests` (synthetic pages) its requests are answered first; drawing
  // can send the next one, so look again after it. A live page can hold a slow
  // appliance read open for minutes, so there the state is taken as it is.
  // One limit covers all rounds: a page that never stops asking is an error.
  async settled() {
    const owner = this.document;
    const until = Date.now() + REQUEST_SETTLE_MS;
    do {
      if (this.awaitRequests) await this.waitForRequests(owner, until - Date.now());
      await this.painted();
    } while (this.awaitRequests && owner?.needsQuiet && !owner.timedOut);
  }

  async capture(dir) {
    const metrics = await this.cdp.send("Page.getLayoutMetrics");
    const size = metrics.cssContentSize || metrics.contentSize;
    const clip = { x: 0, y: 0, width: Math.ceil(size.width), height: Math.min(Math.ceil(size.height), 16_000), scale: 1 };
    const shot = await this.cdp.send("Page.captureScreenshot", { format: "png", captureBeyondViewport: true, clip });
    const buffer = Buffer.from(shot.data, "base64");
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, "full.png"), buffer);
    const image = png.decode(buffer);
    const tiles = png.tiles(image, this.tileSize[0], this.tileSize[1]).map((tile, index) => {
      const name = `tile-${String(index).padStart(2, "0")}-x${tile.x}-y${tile.y}.png`;
      fs.writeFileSync(path.join(dir, name), tile.png);
      return { name, x: tile.x, y: tile.y, width: tile.width, height: tile.height };
    });
    return { image, size: [image.width, image.height], tiles };
  }

  baselineDiff(relDir, image) {
    if (!this.baselineDir) return null;
    const file = path.join(this.baselineDir, relDir, "full.png");
    if (!fs.existsSync(file)) return { missing: true };
    try {
      const result = png.diff(image, png.decode(fs.readFileSync(file)));
      return { ...result, changedFraction: Number(result.changedFraction.toFixed(4)) };
    } catch (error) {
      return { error: error.message };
    }
  }

  async runChecks(width, state) {
    const result = await this.page.evaluate(pageChecks, this.checkOptions);
    const findings = result.findings;
    if (this.axeSource && this.axeWidths.includes(width)) {
      try {
        const hasAxe = await this.page.evaluate(() => typeof window.axe !== "undefined");
        if (!hasAxe) await this.page.evaluate(this.axeSource);
        const axe = await this.page.evaluate(async () => window.axe.run(document, {
          runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"] },
          resultTypes: ["violations"],
        }));
        findings.push(...axeFindings(axe));
      } catch (error) {
        // A required checker that did not run is not a clean result (Sol #1108).
        findings.push({ type: "check-error", severity: "error", text: `axe: ${String(error.message).split("\n")[0].slice(0, 200)}` });
      }
    }
    if (!(state.checks || []).includes("heatmap")) {
      for (const finding of findings) if (finding.type.startsWith("heat-")) finding.severity = "warn";
    }
    return { findings, heat: result.heat, document: result.document, viewport: result.viewport, scanned: result.scanned };
  }

  markKnown(record, state = {}) {
    // A fixture variant's deliberate failure (for example the storage-view
    // outage) is expected there, not a defect.
    const expected = state.expected_findings || [];
    for (const finding of [...record.findings, ...record.widths.flatMap((w) => w.findings)]) {
      if (expected.some((e) => e.type === finding.type && (!e.text || String(finding.text || "").includes(e.text)))) finding.expected = true;
    }
    for (const width of record.widths) {
      for (const finding of width.findings) {
        const stateMatches = (pattern) => (pattern.endsWith("*") ? record.state.startsWith(pattern.slice(0, -1)) : pattern === record.state || pattern === record.baseId);
        const known = (this.inventory.known_findings || []).find((entry) => stateMatches(entry.state)
          && entry.type === finding.type && (!entry.selector || String(finding.selector || "").includes(entry.selector)));
        if (known) finding.known = known.issue;
      }
    }
  }

  // Expand forEachOption steps: one sub-state per option of the select.
  async expandOptions(target, state) {
    const index = (state.steps || []).findIndex((step) => step.forEachOption);
    if (index < 0) return [state];
    const step = state.steps[index];
    const record = this.beginDocument(target, state, { phase: "option-expansion", status: "not-applicable" });
    this.guard.beginState(state.id, { reads: readsFor(this.inventory, state, this.scopeFor(target)), bind: this.bindFor(target) });
    try {
      await this.load(target);
      const driver = this.newDriver(target);
      await driver.runSteps(state.steps.slice(0, index));
      const values = await this.page.locator(step.forEachOption).first().evaluate((select) => Array.from(select.options).filter((o) => !o.disabled).map((o) => o.value));
      return values.slice(0, step.max || 12).map((value) => ({
        ...state,
        id: `${state.id}{${value}}`,
        steps: [...state.steps.slice(0, index), { forEachOption: step.forEachOption, value }, ...state.steps.slice(index + 1)],
      }));
    } finally {
      await this.finishDocument(record, state);
    }
  }

  // One driver per page: it owns the page's dialog and response listeners,
  // which must not accumulate across states.
  newDriver(target) {
    if (!this.driver || this.driver.page !== this.page) {
      this.driver = new CrawlDriver({ page: this.page, guard: this.guard, selections: this.inventory.selections, downloadDir: this.downloadDir, log: this.log });
    }
    this.driver.ready = READY[target.ready] && ((page) => READY[target.ready](page, this.readyTimeoutMs));
    this.driver.withLoadWindow = (fn) => this.withLoadWindow(target, fn);
    this.driver.navigateDocument = (action) => this.navigateDocument(action);
    this.driver.bind = this.bindFor(target);
    this.driver.service = (this.inventory.pages[target.page] || {}).service || "ui";
    this.driver.resetState();
    this.driver.downloads = [];
    this.driver.dialogTexts = [];
    return this.driver;
  }

  // #1120: bound requests are admitted only for the target's system (the
  // runner only gives write states the --write-system target) and the
  // target's own enclosure (from its URL). Fixture runs have no live scope.
  // D-TNJ-20261109-CRAWLER-SWEEP: a storage-view target (storage_view_id in
  // its URL) also binds its view, so a generated storage-view read is
  // admitted for that view only.
  // D-TNJ-20261109-CRAWLER-SVBIND (DayBreak-Blue #1108 r9): every live target
  // binds each key to a value or to null, and null means a request may not
  // carry the key. A storage-view target binds the enclosure its view is
  // bound to (target.viewEnclosure, from viewBoundEnclosure()), which the page
  // may omit (`optional`); with none, any enclosure_id is refused. An
  // enclosure target binds no storage view.
  // beta.7 QA (QuantaStor HA saved view): a view target binds the enclosure
  // its page sends, not the view's backing enclosure. Its URL has no
  // enclosure_id, so app.js (buildSelectionParams) sends the page's live
  // enclosure (target.pageEnclosure: the system's default snapshot
  // enclosure, which the server renders for that URL) on every selection
  // read. A view's backing enclosure can be another enclosure (an HA view
  // whose binding.target_system_id names the partner node), and the page
  // sends it only from storageViewHistoryParams: on the two storage-view
  // history routes, for a selected_enclosure_snapshot view. That one case is
  // a read-only `read_alternates` entry for exactly those routes; windows
  // (writes, LED, appliance loads) ignore it and bind the page enclosure.
  bindFor(target) {
    if (this.fixtureMode) return {};
    let enclosure = null;
    let view = null;
    try {
      const params = new URL(target.url).searchParams;
      enclosure = params.get("enclosure_id") || null;
      view = params.get("storage_view_id") || null;
    } catch {
      enclosure = null;
      view = null;
    }
    const system = target.system || this.writeSystem || null;
    if (view) {
      const pageEnclosure = nonEmpty(target.pageEnclosure);
      const bind = { system_id: system, enclosure_id: pageEnclosure, storage_view_id: view, optional: ["enclosure_id"] };
      const historyEnclosure = target.viewSource === "selected_enclosure_snapshot" ? nonEmpty(target.viewEnclosure) : null;
      if (historyEnclosure && historyEnclosure !== pageEnclosure) {
        bind.read_alternates = [{ key: "enclosure_id", value: historyEnclosure, routes: [...VIEW_HISTORY_ROUTES] }];
      }
      return bind;
    }
    return { system_id: system, enclosure_id: enclosure, storage_view_id: null };
  }

  // #1135: a state that selects a saved system (`selects_system`, the admin
  // page's `[data-existing-system-id]` buttons) sends that system's appliance
  // reads, but the live admin target has no system, and a null binding
  // refuses every system_id. Before the state's window opens, the system it
  // will select is read from the page: the run's bound system (the
  // `--write-system` one) when it has one, else the first listed. Its clicks
  // are pinned to that system's button and, on a live target with no system,
  // the state's binding names that system, so its reads for any other system
  // stay refused. A bound system the page does not list is not-applicable.
  // Nothing listed leaves the state and its null binding unchanged. Fixture
  // runs bind nothing; only the click is pinned.
  async selectSystem(driver, state) {
    const selector = state.selects_system;
    if (!selector) return state;
    const attribute = selectsSystemAttribute(selector);
    if (!attribute) throw new Error(`${state.id}: selects_system ${selector} is not one [attribute] selector`);
    const listed = await this.page.locator(selector).filter({ visible: true })
      .evaluateAll((nodes, name) => nodes.map((node) => node.getAttribute(name)), attribute);
    const ids = listed.filter((id) => typeof id === "string" && id);
    const bound = (driver.bind || {}).system_id;
    let system = null;
    if (typeof bound === "string" && bound) {
      if (!ids.includes(bound)) throw new NotApplicable(`system ${bound} is not listed by ${selector}`);
      system = bound;
    } else {
      system = ids[0] || null;
    }
    if (!system) return state;
    if (bound === null) driver.bind = { ...driver.bind, system_id: system };
    const pinned = `[${attribute}="${system.replace(/["\\]/g, "\\$&")}"]`;
    const pin = (step) => {
      if (!step) return step;
      if (step.click === selector) return { ...step, click: pinned };
      if (step.clickIfPresent === selector) return { ...step, clickIfPresent: pinned };
      return step;
    };
    return { ...state, steps: (state.steps || []).map(pin) };
  }

  // The scope kind whose generated reads a target's states get (an enclosure
  // or a storage view on the main page; one kind on the other pages).
  scopeFor(target) {
    return target.scope || scopeKindFor(target.page, target.url);
  }

  // Sol #1108: a page load may send requests of its own before any state
  // window opens (QuantaStor queues a forced inventory read at startup when its
  // bays are LED-capable, then a forced storage-view read once that answers,
  // which on a real appliance can be long after the page is ready). They are
  // admitted only when the page declares them for the target's platform
  // (qa/ui-states.json load_requests), once per load, bound to the target. The
  // window opens for each navigation or reload and stays open through that
  // document's request settlement; it admits nothing but those reads.
  async withLoadWindow(target, fn) {
    // Do not open the incoming load window while the outgoing page drains.
    await this.waitForRequests(this.document);
    this.endLoadWindow();
    // #1128: a finished state's follow-up window ends when the next page load starts.
    this.endFollowUp();
    const rules = loadRequestsFor(this.inventory, target.page, target.platform);
    if (rules.length) {
      const service = ((this.inventory.pages || {})[target.page] || {}).service || "ui";
      this.guard.openLoad(this.guard.state || target.label, rules, { bind: this.bindFor(target), service });
      this.loadTarget = target.label;
    }
    return fn();
  }

  endFollowUp() {
    if (!this.guard.followUp) return;
    const admitted = this.guard.closeFollowUp();
    if (admitted.length) (this.followUpAdmitted = this.followUpAdmitted || []).push(...admitted);
  }

  endLoadWindow(stateId = this.guard.state) {
    if (!this.guard.load) return;
    const admitted = this.guard.closeLoad();
    if (admitted.length) (this.loadAdmitted = this.loadAdmitted || []).push(...admitted.map((entry) => ({ target: this.loadTarget, state: stateId, ...entry })));
  }

  beginDocument(target, state, extra) {
    const record = {
      target: target.label, page: target.page, state: state.id, baseId: state.baseId || state.id, safety: state.safety,
      status: null, widths: [], findings: [], startedAt: new Date().toISOString(), ...extra,
    };
    this.document = { record, state, pending: new Set() };
    return record;
  }

  documentFinding(owner, type, severity, text, detail) {
    if (!owner) return;
    const { record, state } = owner;
    // Option discovery has its own document. Retain its findings without
    // counting a clean discovery probe as an executed state.
    if (record.phase === "option-expansion" && !record.findings.length) this.records.push(record);
    record.findings.push({ type, severity, text: String(text).slice(0, 300), detail });
    if (record.finishedAt) {
      if (type === "request-failed") record.status = "error";
      this.markKnown(record, state);
    }
  }

  // #1232: the guard keeps state reads after endState(). Keep declared load
  // and follow-up reads available during settlement, not during navigation.
  async finishDocument(record, state) {
    this.guard.endState();
    const owner = this.document;
    await this.waitForRequests(owner);
    this.endFollowUp();
    this.endLoadWindow(state.id);
    if (this.page && this.page.url() !== "about:blank") {
      owner.retiring = true;
      await this.page.goto("about:blank", { waitUntil: "load", timeout: 60_000 }).catch((error) => {
        owner.retiring = false;
        const message = `could not retire the page: ${String(error.message || error).split("\n")[0].slice(0, 260)}`;
        this.aborted ||= message;
        this.documentFinding(owner, "state-error", "error", message);
        record.status = "error";
      });
    }
    if (record.findings.some((finding) => ["request-failed", "settle-timeout"].includes(finding.type))) record.status = "error";
    if (!this.page || this.page.url() === "about:blank") this.document = null;
    this.markKnown(record, state);
    record.finishedAt = new Date().toISOString();
  }

  // Wait for response bodies or failures and then a quiet interval: the page
  // can issue another request as soon as the previous one finishes.
  async waitForRequests(owner, limitMs = REQUEST_SETTLE_MS) {
    if (!owner?.needsQuiet || owner.timedOut) return;
    await new Promise((resolve) => {
      let quiet;
      const done = () => {
        clearTimeout(quiet);
        clearTimeout(deadline);
        owner.onPendingChange = null;
        owner.needsQuiet = false;
        resolve();
      };
      const deadline = setTimeout(() => {
        owner.timedOut = new WeakSet(owner.pending);
        if (!owner.pending.size) {
          this.documentFinding(owner, "settle-timeout", "error", `document did not stay quiet for ${REQUEST_QUIET_MS} ms within ${REQUEST_SETTLE_MS} ms`);
        }
        for (const request of owner.pending) {
          this.documentFinding(owner, "settle-timeout", "error", `${requestName(request)} did not settle within ${REQUEST_SETTLE_MS} ms`);
        }
        done();
      }, Math.max(0, limitMs));
      owner.onPendingChange = () => {
        clearTimeout(quiet);
        if (!owner.pending.size) quiet = setTimeout(done, REQUEST_QUIET_MS);
      };
      owner.onPendingChange();
    });
  }

  // Reloads and busy retries replace a document within the same state. Keep
  // its tracker until commit, but tag the incoming navigation separately.
  async navigateDocument(action) {
    const outgoing = this.document;
    await this.waitForRequests(outgoing);
    const incoming = { record: outgoing.record, state: outgoing.state, pending: new Set() };
    this.navigation = incoming;
    outgoing.retiring = true;
    try {
      const response = await action();
      this.document = incoming;
      return response;
    } finally {
      this.navigation = null;
      if (this.document === outgoing) {
        outgoing.retiring = false;
        await this.waitForRequests(incoming);
      }
    }
  }

  async load(target) {
    // Serialize and space page loads on a live stack (Archive load rules).
    const wait = this.lastLoad + this.paceMs - Date.now();
    if (wait > 0) await new Promise((resolve) => setTimeout(resolve, wait));
    this.lastLoad = Date.now();
    const started = Date.now();
    await this.withLoadWindow(target, async () => {
      this.debug(`goto ${target.label}`);
      await navigate(this.page, () => this.navigateDocument(() => this.page.goto(target.url, { waitUntil: "domcontentloaded", timeout: 300_000 })));
      this.debug("width");
      await this.setWidth(this.widths[0]);
      this.debug("ready");
      if (READY[target.ready]) await READY[target.ready](this.page, this.readyTimeoutMs);
      await this.painted();
    });
    this.debug("loaded");
    return Date.now() - started;
  }

  async crawlTarget(target, states) {
    if (this.aborted || this.signal?.aborted) return;
    if (!this.page) await this.openPage();
    // A fixture variant page runs only its own states, and a default page none of them.
    const own = states.filter((state) => (state.variant || null) === (target.variant || null));
    for (const base of own) {
      if (this.aborted || this.signal?.aborted) return;
      let expanded;
      try {
        expanded = await this.expandOptions(target, base);
      } catch (error) {
        expanded = [base];
      }
      for (const state of expanded) {
        if (this.aborted || this.signal?.aborted) return;
        await this.crawlState(target, state);
      }
    }
  }

  // Why a state does not apply to this target, decided after the page loads
  // and before any step runs; null when it applies. `requires`: a visible
  // element. `requires_enabled` (#1143): that element is also enabled, so a
  // control the page renders disabled (the CORE disk sync with SSH off or
  // writes off) is not-applicable there instead of a failed actuation. It is
  // only a precondition: a control that is enabled here and then fails its
  // steps (a disabled click included) keeps its fail-closed result.
  async unmetRequirement(state) {
    if (!state.requires) return null;
    const located = this.page.locator(state.requires).filter({ visible: true });
    if (!(await located.count())) return `requires ${state.requires}`;
    if (state.requires_enabled === true && !(await located.first().isEnabled())) return `requires ${state.requires} enabled; it is disabled here`;
    return null;
  }

  async crawlState(target, state) {
    const relDir = path.join(safeName(target.label), safeName(state.id));
    const record = this.beginDocument(target, state);
    this.log(`${target.label} ${state.id}: start`);
    this.guard.beginState(state.id, { reads: readsFor(this.inventory, state, this.scopeFor(target)), bind: this.bindFor(target) });
    let driver = null;
    try {
      const readyMs = await this.load(target);
      if (readyMs > this.budgets.readyMs) record.findings.push({ type: "slow-ready", severity: "warn", text: `${target.label} ready in ${readyMs} ms`, detail: { ms: readyMs, budgetMs: this.budgets.readyMs } });
      record.readyMs = readyMs;
      const unmet = await this.unmetRequirement(state);
      if (unmet) {
        record.status = "not-applicable";
        record.reason = unmet;
      } else {
        driver = this.newDriver(target);
        driver.resetState();
        const selected = await this.selectSystem(driver, state);
        this.signal?.throwIfAborted();
        const outcome = await runState(driver, selected, { allow: this.allow, confirmPreview: this.confirmPreview, writeRecovery: this.writeRecovery });
        if (outcome.status === "revert-failed" && (this.ledger && selected.safety === "led" || this.writeRecovery && selected.safety === "app-write-revert")) {
          this.aborted ||= `${selected.safety} recovery uncertain`;
        }
        record.status = outcome.status;
        Object.assign(record, { outcome });
        if (state.safety !== "read" && state.safety !== "forbidden" || outcome.status === "previewed" || outcome.status === "preview-failed") this.actuations.push({ target: target.label, ...outcome, dialogs: driver.dialogTexts });
        // Only the out-of-band settled readback may release an identify lease.
        if (this.auditSpecs && outcome.status === "done") {
          await this.settled();
          record.rendered = await this.page.evaluate(renderedKeys, this.auditSpecs).catch(() => []);
        }
        if (outcome.status === "revert-failed") record.findings.push({ type: "revert-failed", severity: "error", text: outcome.error });
        if (driver.downloads.length) record.downloads = driver.downloads.map((file) => path.relative(this.outDir, file));
      }
    } catch (error) {
      if (error instanceof NotApplicable) {
        record.status = "not-applicable";
        record.reason = error.message;
      } else {
        record.status = "error";
        record.findings.push({ type: "state-error", severity: "error", text: String(error.message || error).split("\n")[0].slice(0, 300) });
      }
    }
    const capture = ["done", "previewed"].includes(record.status);
    if (capture) {
      for (const width of this.widths) {
        const entry = { width, findings: [] };
        try {
          await this.setWidth(width);
          await this.settled();
          const checks = await this.runChecks(width, state);
          Object.assign(entry, { heat: checks.heat, document: checks.document, scanned: checks.scanned });
          entry.findings = checks.findings;
          const dir = path.join(this.outDir, "states", relDir, String(width));
          const shot = await this.capture(dir);
          entry.full = path.relative(this.outDir, path.join(dir, "full.png"));
          entry.size = shot.size;
          entry.tiles = shot.tiles.map((tile) => ({ ...tile, file: path.relative(this.outDir, path.join(dir, tile.name)) }));
          entry.diff = this.baselineDiff(path.join("states", relDir, String(width)), shot.image);
          const visual = visualDiffFinding(entry.diff);
          if (visual) entry.findings.push(visual);
        } catch (error) {
          entry.findings.push({ type: "capture-error", severity: "error", text: String(error.message || error).split("\n")[0].slice(0, 300) });
        }
        record.widths.push(entry);
      }
      try {
        await this.setWidth(this.widths[0]);
      } catch {
        // next state reloads anyway
      }
    }
    await this.finishDocument(record, state);
    this.records.push(record);
    const counts = record.widths.reduce((sum, w) => sum + w.findings.filter((f) => f.severity === "error" && !f.known && !f.expected).length, 0) + record.findings.filter((f) => f.severity === "error" && !f.expected).length;
    this.log(`${target.label} ${state.id}: ${record.status}${record.reason ? ` (${record.reason})` : ""}, ${counts} error findings`);
    return record;
  }
}

// The visual-diff finding for a baseline comparison, or null. A screenshot
// whose size changed is always a finding naming both sizes (Codex
// PRRT_kwDOSAqK-M61JfVj: png.diff compares only the common area, so a page
// that lost its bottom half read 0% changed). Same-size images keep the
// changed-pixel threshold.
const VISUAL_DIFF_THRESHOLD = 0.02;
function visualDiffFinding(diff) {
  if (!diff || typeof diff.changedFraction !== "number") return null;
  const changed = `${Math.round(diff.changedFraction * 100)}%`;
  if (diff.sizeChanged) {
    const [bw, bh] = diff.before || [];
    const [aw, ah] = diff.after || [];
    return { type: "visual-diff", severity: "info", text: `size changed ${bw}x${bh} -> ${aw}x${ah} vs baseline (common area changed ${changed})`, detail: diff };
  }
  if (diff.changedFraction > VISUAL_DIFF_THRESHOLD) return { type: "visual-diff", severity: "info", text: `changed ${changed} vs baseline`, detail: diff };
  return null;
}

// D-TNJ-20261109-CRAWLER-SVBIND: the enclosure a storage view is bound to, as
// the app derives it: its runtime backing_enclosure_id. The backend builds it
// from the snapshot of the view's own target (inventory.py): a snapshot (SES)
// view's enclosure, or for an inventory_binding view the snapshot of its
// binding.target_system_id (on a QuantaStor HA pair, possibly the partner
// node) or else the page's. So it is not always the page's live enclosure
// (beta.7 QA); bindFor() binds that one and uses this value only for a
// snapshot view's history reads. null when the view names none.
function viewBoundEnclosure(view) {
  return nonEmpty(view && view.backing_enclosure_id);
}

function nonEmpty(value) {
  return typeof value === "string" && value ? value : null;
}

// The only routes on which app.js sends a storage view's own backing
// enclosure instead of the page's (storageViewHistoryParams, used by
// getSelectedHistoryTarget and heatmapHistoryScopeRequest, and only for a
// selected_enclosure_snapshot view).
const VIEW_HISTORY_ROUTES = Object.freeze([
  "GET /api/storage-views/{view_id}/history",
  "GET /api/storage-views/{view_id}/slots/{slot_index}/history",
]);

module.exports = { Crawler, READY, safeName, keySpec, renderedKeys, viewBoundEnclosure, visualDiffFinding, VIEW_HISTORY_ROUTES };
