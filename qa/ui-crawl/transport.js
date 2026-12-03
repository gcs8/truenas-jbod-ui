"use strict";

// Request routing for the UI coverage crawler (#ui-coverage).
//
// Every request goes through the RequestGuard first. Then either:
//   - fixture mode: answer from the synthetic fixture (CI, no stack), or
//   - live mode: pass through, serving repeated read API answers from a
//     short-lived harness cache so that reloading a page for every state does
//     not repeat appliance reads (Archive load rules). Any admitted write
//     clears the cache.

const fs = require("node:fs");
const path = require("node:path");
const { WRITE_CLASSES } = require("./guard");
const { armedEntry } = require("./ledger");

const REPO_ROOT = path.resolve(__dirname, "..", "..");
const STATIC_ROOTS = {
  ui: path.join(REPO_ROOT, "app", "static"),
  offline: path.join(REPO_ROOT, "app", "static"),
  admin: path.join(REPO_ROOT, "admin_service", "static"),
  history: path.join(REPO_ROOT, "history_service", "static"),
};

class ReadCache {
  constructor({ ttlMs = 15 * 60_000, maxEntries = 600, maxBytes = 12 * 1024 * 1024 } = {}) {
    this.ttlMs = ttlMs;
    this.maxEntries = maxEntries;
    this.maxBytes = maxBytes;
    this.entries = new Map();
    this.hits = 0;
    this.misses = 0;
  }

  key(method, url, body) {
    return `${method} ${url} ${body || ""}`;
  }

  get(key) {
    const entry = this.entries.get(key);
    if (!entry) return null;
    if (Date.now() - entry.at > this.ttlMs) {
      this.entries.delete(key);
      return null;
    }
    return entry;
  }

  set(key, value) {
    if (value.body.length > this.maxBytes) return;
    if (this.entries.size >= this.maxEntries) this.entries.delete(this.entries.keys().next().value);
    this.entries.set(key, { ...value, at: Date.now() });
  }

  clear() {
    this.entries.clear();
  }
}

function cacheable(method, url) {
  if (!url.pathname.startsWith("/api/")) return false;
  if (url.pathname === "/api/release-status" || url.pathname.startsWith("/api/export/")) return false;
  // A later poll must reach the server; neither progress nor a one-use purge
  // proof is a reusable crawl response.
  if (url.pathname === "/api/admin/history/orphaned") return false;
  if (method === "GET") return true;
  return method === "POST" && /\/smart-batch$|^\/api\/history\/scopes\/bundle$/.test(url.pathname);
}

// A transport error or a gateway response cannot speak for a pending press.
// Any status with the application's pre-dispatch header is known not to have
// acted; every other failure remains completion-unknown.
function ledDispatchNotStarted(response) {
  return String(response.headers()["x-led-dispatch"] || "").toLowerCase() === "not-started";
}

function recordLedRefusal(ledger, lease, response) {
  const status = response.status();
  const refused = ledDispatchNotStarted(response);
  ledger.update({ requestId: lease.requestId }, { responseStatus: status, pending: !refused });
  return { status, refused };
}

async function issueLedLease(route, ledger, lease) {
  const response = await route.fetch({
    maxRedirects: 0,
    maxRetries: 0,
    timeout: 60_000,
    postData: JSON.stringify({ action: "ISSUE", lease_generation: lease.generation }),
  });
  try {
    if (!response.ok()) {
      const { status, refused } = recordLedRefusal(ledger, lease, response);
      throw new Error(`LED lease issue answered ${status}; ${refused ? "not dispatched" : "completion unknown"}; lease retained`);
    }
    const ack = await response.json();
    if (ack?.ok !== true || ack.lease_issued !== true || String(ack.slot) !== lease.slot ||
        ack.lease_generation !== lease.generation || typeof ack.lease_boot_epoch !== "string") {
      throw new Error("LED lease issue not acknowledged for its generation; lease retained");
    }
    ledger.update({ requestId: lease.requestId }, { leaseBootEpoch: ack.lease_boot_epoch });
    return ack.lease_boot_epoch;
  } finally {
    await response.dispose();
  }
}

async function forwardLed(route, ledger, lease, body) {
  let bootEpoch = lease.leaseBootEpoch;
  if (lease.action === "IDENTIFY") bootEpoch = await issueLedLease(route, ledger, lease);
  const forwarded = JSON.stringify({
    ...JSON.parse(body),
    lease_generation: lease.generation,
    ...(bootEpoch ? { lease_boot_epoch: bootEpoch } : {}),
  });
  const response = await route.fetch({ maxRedirects: 0, maxRetries: 0, timeout: 60_000, postData: forwarded });
  try {
    if (!response.ok()) {
      const { status, refused } = recordLedRefusal(ledger, lease, response);
      throw new Error(`LED request answered ${status}; ${refused ? "not dispatched" : "completion unknown"}; lease retained`);
    }
    const ack = await response.json();
    if (ack?.ok !== true || String(ack.slot) !== lease.slot ||
        ack.requested_active !== (lease.action === "IDENTIFY") ||
        ack.lease_generation !== lease.generation ||
        (lease.action === "IDENTIFY" && ack.lease_boot_epoch !== bootEpoch)) {
      throw new Error("LED request not acknowledged for its lease generation; lease retained");
    }
    ledger.update({ requestId: lease.requestId }, { pending: false });
    return await route.fulfill({ response });
  } finally {
    await response.dispose();
  }
}

// origins: { ui: "http://host:port", history: ..., admin: ..., offline: ... }
// `fixture` answers every admitted request (CI). `local` may answer a request
// itself (live mode: downloaded offline copies) and returns false to let it
// continue to the stack through the read cache.
async function installRoutes(context, { guard, origins, fixture = null, local = null, cache = null, stats, ledger = null, signal = null, onLedError = () => {} }) {
  const inflight = new Set();
  const serviceFor = (url) => Object.entries(origins).find(([, origin]) => origin && new URL(origin).origin === url.origin)?.[0] || null;
  await context.route("**/*", (route) => {
    const task = (async () => {
      const request = route.request();
      const method = request.method();
      let url;
      try {
        url = new URL(request.url());
      } catch {
        return route.abort();
      }
      const body = request.postData();
      const verdict = guard.admit({ method, url: url.href, body });
      if (!verdict.allowed) {
        stats.blocked.push(`${method} ${url.pathname} (${verdict.reason})`);
        return route.abort("blockedbyclient");
      }
      if (verdict.cls === "appliance-load") {
        (stats.applianceLoads = stats.applianceLoads || []).push(`${method} ${url.pathname}${url.search}`);
        if (cache) cache.clear();
      }
      let lease;
      if (WRITE_CLASSES.has(verdict.cls)) {
        if (verdict.cls === "led" && !fixture) {
          if (!ledger) throw new Error("LED request without an LED ledger and watchdog is refused");
          const action = JSON.parse(body).action;
          if (signal?.aborted && action !== "CLEAR") throw new Error("crawl stopping; IDENTIFY refused");
          lease = ledger.arm(armedEntry(url.href, verdict.state), action);
        }
        stats.writes.push(`${method} ${url.pathname}${url.search}`);
        if (cache) cache.clear();
      }
      if (lease) {
        try {
          // ISSUE binds the generation to this application-process boot before
          // IDENTIFY can act. CLEAR reuses the durable generation and boot epoch.
          await forwardLed(route, ledger, lease, body);
        } catch (error) {
          onLedError();
          throw error;
        }
        return;
      }
      const info = { method, url, service: serviceFor(url), body: request.postData() };
      if (fixture) return fixture(route, info);
      if (local && (await local(route, info))) return undefined;
      // Verification reads (LED off, mapping precondition) must see the
      // server's current answer, never a cached one.
      const fresh = typeof request.headers === "function" && Boolean(request.headers()["x-ui-crawl-fresh"]);
      if (cache && !fresh && cacheable(method, url)) {
        const key = cache.key(method, url.href, request.postData());
        const hit = cache.get(key);
        if (hit) {
          cache.hits += 1;
          return route.fulfill({ status: hit.status, headers: hit.headers, body: hit.body });
        }
        cache.misses += 1;
        const response = await route.fetch({ maxRedirects: 0, timeout: 300_000 });
        const body = await response.body();
        const headers = response.headers();
        if (response.status() < 400) cache.set(key, { status: response.status(), headers, body });
        return route.fulfill({ status: response.status(), headers, body });
      }
      return route.continue();
    })().catch((error) => {
      let where = "?";
      try {
        where = `${route.request().method()} ${new URL(route.request().url()).pathname}`;
      } catch {
        // keep "?"
      }
      stats.routeErrors.push(`${where}: ${String(error && error.message ? error.message : error).split("\n")[0].slice(0, 160)}`);
      return route.abort().catch(() => {});
    });
    inflight.add(task);
    task.finally(() => inflight.delete(task));
    return task;
  });
  return {
    async drain() {
      await Promise.allSettled([...inflight]);
    },
  };
}

// Synthetic answers for CI. `data` is scripts/build_ui_crawl_fixture.py output.
function fixtureHandler(data, { writes = [] } = {}) {
  return async (route, { method, url, service: rawService }) => {
    // Fixture variants (ui-write-sign-in, ui-storage-views-error) have their
    // own documents and otherwise answer like their base service.
    const service = String(rawService || "ui").replace(/-.*$/, "");
    const variant = String(rawService || "").includes("-") ? String(rawService).slice(String(rawService).indexOf("-") + 1) : null;
    const pageKey = `${rawService}:${url.pathname}`;
    const key = `${service}:${url.pathname}`;
    const document = data.pages[pageKey] !== undefined ? data.pages[pageKey] : data.pages[key];
    if (method === "GET" && document !== undefined) {
      return route.fulfill({ contentType: "text/html; charset=utf-8", body: document });
    }
    if (variant === "storage-views-error" && url.pathname === "/api/storage-views") {
      return route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "synthetic storage-view outage" }) });
    }
    if (url.pathname.startsWith("/static/")) {
      const root = STATIC_ROOTS[service] || STATIC_ROOTS.ui;
      const file = path.join(root, url.pathname.slice("/static/".length));
      if (file.startsWith(root) && fs.existsSync(file) && fs.statSync(file).isFile()) return route.fulfill({ path: file });
      return route.fulfill({ status: 404, body: "" });
    }
    if (method !== "GET" && method !== "HEAD") {
      writes.push(`${method} ${url.pathname}`);
      if (/\/smart-batch$/.test(url.pathname)) {
        let slots = [];
        try {
          slots = JSON.parse(route.request().postData() || "{}").slots || [];
        } catch {
          slots = [];
        }
        const summaries = slots.filter((slot) => data.smart_batch && data.smart_batch[String(slot)]).map((slot) => ({ slot, summary: data.smart_batch[String(slot)] }));
        return route.fulfill({ contentType: "application/json", body: JSON.stringify({ summaries }) });
      }
      if (/\/led$/.test(url.pathname)) {
        const action = /CLEAR/.test(route.request().postData() || "") ? false : true;
        return route.fulfill({ contentType: "application/json", body: JSON.stringify({ ok: true, identify_active: action, requested_active: action, confirmed: true, slot: Number(url.pathname.split("/")[3]) }) });
      }
      return route.fulfill({ contentType: "application/json", body: JSON.stringify({ ok: true }) });
    }
    // A variant's own answer first (the QuantaStor variant's inventory), then the base service's.
    const answer = data.api[pageKey] !== undefined ? data.api[pageKey] : data.api[key];
    if (answer !== undefined) return route.fulfill({ contentType: "application/json", body: JSON.stringify(answer) });
    return route.fulfill({ status: 404, contentType: "application/json", body: JSON.stringify({ detail: "not in the synthetic fixture" }) });
  };
}

module.exports = { installRoutes, fixtureHandler, ReadCache, cacheable };
