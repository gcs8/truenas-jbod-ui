"use strict";

// A separate process owns the real signal handlers. The fake application store
// survives its death. No browser, socket, or external service is involved.
const fs = require("node:fs");
const path = require("node:path");
// The preload must not import the CLI before Node selects it as main.
const { runState } = require("../../../qa/ui-crawl/actuation");
const { RequestGuard } = require("../../../qa/ui-crawl/guard");
const { loadInventory } = require("../../../qa/ui-crawl/inventory");
const dir = process.env.HOME;
const store = path.join(dir, "store.json");
const read = () => JSON.parse(fs.readFileSync(store, "utf8"));
const save = (rows) => fs.writeFileSync(store, JSON.stringify(rows));

// Preload this file for restart checks. Record every attempted read and refuse
// discovery or any mutation, even if verification were to use the wrong URL.
global.fetch = async (input, options) => {
  const url = new URL(input);
  fs.appendFileSync(path.join(dir, "reads"), `${options?.method || "GET"} ${url.href}\n`);
  if (options?.method && options.method !== "GET" || !["/api/mappings/export", "/api/sas-fabric"].includes(url.pathname)) throw Error("unexpected request");
  const system = fs.existsSync(path.join(dir, "wrong-scope")) ? "sys-b" : "sys-a";
  const scopeFile = path.join(dir, "mapping-scope");
  const scope = fs.existsSync(scopeFile) ? JSON.parse(fs.readFileSync(scopeFile)) : "enc-a";
  return new Response(JSON.stringify({ system_id: system, enclosure_id: scope, selected_enclosure_id: "enc-a", mappings: read(), aliases: read() }));
};

async function run() {
  const cli = require("../../../scripts/ui_crawl");
  const ui = cli.FIXTURE_ORIGINS.ui;
  const [kind, point, signal, enclosure = "enc-a"] = process.argv.slice(2);
  const pause = async (phase) => {
    if (phase !== point) return;
    if (signal === "SIGKILL") process.kill(process.pid, signal);
    else await new Promise((resolve) => {
      const timeout = setTimeout(() => process.exit(97), 5000);
      process.once(signal, () => { clearTimeout(timeout); setImmediate(resolve); });
      process.kill(process.pid, signal);
    });
  };
  const event = (name) => fs.appendFileSync(path.join(dir, "events"), `${name}\n`);
  const ledger = point === "stop-order" ? { entries() { event("sweep"); return []; } } : null;
  const guards = cli.createExitGuards({ outDir: dir, ui, ledger }).install();
  const state = loadInventory().states.find((s) => s.id === (kind === "notes" ? "main.mapping.notes" : "main.rename.save"));
  const guard = new RequestGuard({ origins: { ui } });
  const bind = { system_id: "sys-a", enclosure_id: enclosure };
  const prior = read();
  const driver = {
    guard, bind, vars: {}, service: "ui",
    async semanticSnapshot() { return { [state.semantic_reads[0].path]: read() }; },
    async runSteps(steps, vars) {
      if (steps === state.capture) {
        Object.assign(vars, kind === "notes" ? { slot: "5" } : { object_id: "enc-a", alias: prior[0].label });
        await pause("capture");
      } else if (steps === state.verify) {
        await pause("verify");
        if (point === "dirty") save([{ notes: "still present" }]);
      } else {
        const revert = steps === state.revert;
        const method = kind === "notes" && revert ? "DELETE" : "POST";
        const endpoint = kind === "notes" ? "/api/slots/5/mapping" : "/api/sas-fabric/aliases";
        const query = new URLSearchParams(bind);
        if (method === "DELETE") query.set("expected_revision", "0".repeat(64));
        const body = JSON.stringify(kind === "notes" ? { notes: "probe", clear_identify_after_save: false } : { object_kind: "enclosure", scope: "system", object_id: "enc-a", label: revert ? prior[0].label : "probe" });
        if (!guard.admit({ method, url: `${ui}${endpoint}?${query}`, body }).allowed) throw Error("fake write refused");
        if (!revert) {
          const journal = path.join(dir, ".tnj-crawl-write.json");
          if (fs.existsSync(journal)) fs.copyFileSync(journal, path.join(dir, "before-post"));
          await pause("inflight");
        }
        save(revert ? prior : [{ notes: "probe" }]);
        fs.appendFileSync(path.join(dir, "events"), revert ? "revert\n" : "commit\n");
        await pause(revert ? "revert" : "commit");
        if (!revert && point === "stop-order") {
          await pause(point);
          // Schedule a later target while the active revert is still outstanding.
          const { Crawler } = require("../../../qa/ui-crawl/crawler");
          const crawler = new Crawler({ signal: guards.signal, writeRecovery: guards.writeRecovery, inventory: {}, widths: [1], outDir: dir });
          crawler.page = {};
          crawler.crawlState = async () => event("next-state");
          await crawler.crawlTarget({}, [{ id: "next" }]);
        }
        if (!revert) await pause("dirty");
      }
    },
  };
  const result = await runState(driver, state, { allow: ["app-write-revert"], writeRecovery: guards.writeRecovery });
  if (result.status !== "done") process.exitCode = 2;
}

if (require.main === module) run().catch(() => { process.exitCode = 2; });
