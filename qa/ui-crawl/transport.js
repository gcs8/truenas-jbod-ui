"use strict";

// Request routing for the UI coverage crawler (#ui-coverage).
//
// Every request goes through the RequestGuard first. Then either:
//   - fixture mode: answer from the synthetic fixture (CI, no stack), or
//   - live mode: pass through, serving repeated read API answers from a
//     short-lived harness cache so that reloading a page for every state does
//     not repeat appliance reads (Archive load rules). A live request that
//     could change something never gets here: the guard admits those on the
//     fixture's own hosts only, and without a fixture they are refused here too.
//     The browser follows a redirect without asking this handler again, a
//     307 or 308 with the same method and body. So the harness fetches every
//     live request itself and follows nothing: a 3xx answer is refused, never
//     handed to the browser and never cached. WebSockets are refused.

const fs = require("node:fs");
const path = require("node:path");
const { WRITE_CLASSES } = require("./guard");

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

// Where a 3xx answer points, for the report: no query, it may hold a token.
function redirectTarget(location, from) {
  if (!location) return "no address";
  try {
    const to = new URL(location, from);
    return to.origin === new URL(from).origin ? to.pathname : `${to.origin}${to.pathname}`;
  } catch {
    return "an unreadable address";
  }
}
// A 304 says that nothing has changed; it points nowhere.
const isRedirect = (status) => status >= 300 && status < 400 && status !== 304;

// origins: { ui: "http://host:port", history: ..., admin: ..., offline: ... }
// `fixture` answers every admitted request (CI). `local` may answer a request
// itself (live mode: downloaded offline copies) and returns false to let it
// continue to the stack through the read cache.
async function installRoutes(context, { guard, origins, fixture = null, local = null, cache = null, stats }) {
  const inflight = new Set();
  const serviceFor = (url) => Object.entries(origins).find(([, origin]) => origin && new URL(origin).origin === url.origin)?.[0] || null;
  if (!fixture) {
    await context.routeWebSocket(/.*/, (socket) => {
      stats.blocked.push(`WebSocket ${new URL(socket.url()).pathname} (not allowed on a real system)`);
      return socket.close();
    });
  }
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
      if (WRITE_CLASSES.has(verdict.cls)) {
        if (!fixture) throw new Error("a write without the synthetic fixture is refused");
        stats.writes.push(`${method} ${url.pathname}${url.search}`);
      }
      const info = { method, url, service: serviceFor(url), body: request.postData() };
      if (fixture) return fixture(route, info);
      if (local && (await local(route, info))) return undefined;
      const key = cache && cacheable(method, url) ? cache.key(method, url.href, info.body) : null;
      const hit = key && cache.get(key);
      if (hit) {
        cache.hits += 1;
        return route.fulfill({ status: hit.status, headers: hit.headers, body: hit.body });
      }
      if (key) cache.misses += 1;
      const response = await route.fetch({ maxRedirects: 0, timeout: 300_000 });
      const status = response.status();
      // The body below is already unpacked, so its packed size and encoding no longer apply.
      const { "content-encoding": _encoding, "content-length": _length, ...headers } = response.headers();
      if (isRedirect(status)) {
        stats.blocked.push(`${method} ${url.pathname} (answered ${status}, a redirect to ${redirectTarget(headers.location, url)}; not followed)`);
        return route.abort();
      }
      const answer = { status, headers, body: await response.body() };
      if (key && status < 300) cache.set(key, answer);
      return route.fulfill(answer);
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

module.exports = { installRoutes, fixtureHandler, ReadCache, cacheable, isRedirect, redirectTarget };
