"use strict";

// Complete checked-in page and scripts, synthetic transport only. No live stack.
const { test, expect } = require("@playwright/test");
test.use({ serviceWorkers: "block" });
// Every test has its own page and synthetic server state, so the file may use
// all Playwright workers.
test.describe.configure({ mode: "parallel" });
const fs = require("node:fs");
const path = require("node:path");
const { execFileSync } = require("node:child_process");
const root = path.resolve(__dirname, "..");
const keep = "__TRUENAS_JBOD_KEEP_EXISTING_VALUE__";
const view = (id, target, devices = []) => ({
  id, label: id, kind: "manual", template_id: "synthetic-manual", enabled: true, order: id === "view-a" ? 10 : 20,
  render: { show_in_main_ui: true, show_in_admin_ui: true },
  binding: { mode: "manual", target_system_id: target, device_names: devices },
});
const systems = ["a", "b"].map((id) => ({
  id: `system-${id}`, label: `Synthetic ${id.toUpperCase()}`, platform: "quantastor",
  truenas_host: `node-${id}.example.test`, api_user: "synthetic", api_password_configured: true,
  ssh_enabled: false, ha_enabled: true,
  ha_nodes: ["a", "b"].map((node) => ({ system_id: `node-${node}`, label: `Node ${node.toUpperCase()}`, host: `node-${node}.example.test` })),
  storage_views: [view("view-a", "node-a"), view("view-b", "node-b")],
}));
const bootstrap = {
  runtime: { mode: "docker", available: true, containers: [] },
  systems, profiles: [{ id: "synthetic-profile", label: "Synthetic profile", rows: 1, columns: 2, slot_count: 2, slot_layout: [[0, 1]] }, { id: "synthetic-second", label: "Synthetic second", rows: 1, columns: 2, slot_count: 2, slot_layout: [[0, 1]] }],
  setup_platform_defaults: { quantastor: { ssh_commands: ["synthetic-read-only-command"] } },
  default_system_id: "system-a", admin: {},
  storage_view_templates: [{ id: "synthetic-manual", label: "Synthetic manual", kind: "manual", slot_count: 2, rows: 1, columns: 2 }],
};
const renderFixture = (fixture) => execFileSync(process.env.PYTHON || "python", ["-c", `
import json, sys
from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup
env = Environment(loader=FileSystemLoader(sys.argv[1]), autoescape=True)
env.filters['script_json_text'] = lambda text: Markup(text.replace('<', '\\\\u003c'))
print(env.get_template('index.html').render(admin_bootstrap_json=sys.stdin.read(), url_for=lambda name, path: '/static/' + path))
`, path.join(root, "admin_service/templates")], { input: JSON.stringify(fixture), encoding: "utf8" });
const html = renderFixture(bootstrap);

async function openFixture(page, { platformBindings = false, beforeCandidate = null } = {}) {
  const pending = { saves: [], candidates: [], edits: [], states: 0, lists: 0, restores: [], inspections: 0, heldStates: [], holdState: false, errors: [], unexpected: [], state: JSON.parse(JSON.stringify(bootstrap)) };
  if (platformBindings) {
    pending.state.storage_view_templates[0].default_binding = view("view-a", "node-a").binding;
    pending.state.storage_view_templates[0].platform_binding_defaults = {
      esxi: { mode: "manual", device_names: ["synthetic-esxi-member"] },
    };
  }
  const fixtureHtml = platformBindings ? renderFixture(pending.state) : html;
  page.on("pageerror", (error) => pending.errors.push(error.message));
  await page.route("**/*", async (route) => {
    const url = new URL(route.request().url());
    const json = (body, status = 200) => route.fulfill({ status, json: body });
    if (url.origin !== "https://admin.example.test") {
      pending.unexpected.push(url.href);
      return route.abort();
    }
    if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: fixtureHtml });
    if (["admin_elements.js", "admin.js", "admin_backup_model.js", "admin_backups.js", "admin_profile_model.js", "admin_bmc_bays.js", "admin_restore.js", "admin_failed_disks.js", "admin_proxmox.js", "admin.css", "logo.svg"].some((name) => url.pathname === `/static/${name}`)) {
      // Optional exact predecessor bytes allow semantic RED replay without editing the candidate.
      const source = url.pathname === "/static/admin.js" && process.env.ADMIN_DRAFT_SCRIPT
        ? path.resolve(process.env.ADMIN_DRAFT_SCRIPT) : path.join(root, "admin_service", url.pathname);
      return route.fulfill({ path: source });
    }
    if (url.pathname === "/api/admin/system-setup") {
      pending.saves.push({ body: route.request().postDataJSON(), respond: json });
      return;
    }
    if (url.pathname === "/api/admin/storage-views/candidates") {
      if (beforeCandidate) await beforeCandidate(url);
      pending.candidates.push({ request: route.request(), system: url.searchParams.get("system_id"), target: url.searchParams.get("target_system_id"), respond: json });
      return;
    }
    if (url.pathname === "/api/admin/tls/inspect") return json({ inspection: { host: "node-a.example.test", leaf: { san_dns: ["tls.example.test", "second.example.test"] } } });
    if (url.pathname === "/api/admin/ssh-keys") return json({ keys: pending.state.ssh_keys || [] });
    if (["/api/admin/tls/trust-remote", "/api/admin/tls/import", "/api/admin/system-setup/quantastor-nodes", "/api/admin/ssh-keys/generate", "/api/admin/system-setup/bootstrap", "/api/admin/profiles"].includes(url.pathname)) {
      pending.edits.push({ path: url.pathname, body: route.request().postDataJSON(), respond: json });
      return;
    }
    if (url.pathname === "/api/admin/state") {
      pending.states++;
      if (pending.holdState) { pending.heldStates.push({ respond: json }); return; }
      return json(pending.state);
    }
    if (url.pathname === "/api/admin/backups") {
      pending.lists++;
      return json({ available: true, classes: {}, targets: [], artifacts: ["first", "second"].map(id => ({
        id, backup_class: "config", state: "ok", restorable: true, verified: true,
        created_at: "2026-01-01T00:00:00Z", size: 128, location: { provider: "local" }, encryption_mode: "plaintext",
      })) });
    }
    if (url.pathname.endsWith("/restore/inspect")) {
      return json({ encryption_mode: "plaintext", inspection_receipt: `synthetic-receipt-${++pending.inspections}`, systems: [] });
    }
    if (url.pathname.endsWith("/restore/import")) {
      pending.restores.push({ path: url.pathname, headers: route.request().headers(), respond: json });
      return;
    }
    if (url.pathname === "/api/admin/storage-views/live-enclosures") return json({ enclosures: [], system_id: url.searchParams.get("system_id") });
    if (url.pathname === "/api/admin/history/orphaned") return json({ orphaned_systems: [] });
    if (url.pathname === "/api/admin/history/failed-disks") return json({ history: true, disks: [], more: false, counted: 0 });
    if (url.pathname === "/api/admin/system-setup/sudoers-preview") return json({ content: "Synthetic preview" });
    pending.unexpected.push(url.pathname);
    return json({ detail: "Unmocked synthetic endpoint" }, 404);
  });
  await page.goto("https://admin.example.test/");
  await page.locator('[data-existing-system-id="system-a"]').click();
  await expect(page.locator("#setup-system-id")).toHaveValue("system-a");
  await page.locator("details").evaluateAll((nodes) => nodes.forEach((node) => { node.open = true; }));
  pending.initialCandidate = await newTargetCandidate(pending, 0, "system-a", "node-a");
  // Discovery dispatch can precede the queued storage-view paint.
  await expect(page.locator('[data-storage-view-id="view-b"]')).toBeVisible();
  return pending;
}
test("an unavailable candidate list does not paint an empty-list message", async ({ page }) => {
  const pending = await openFixture(page);
  await pending.initialCandidate.respond({ ok: false, detail: "SSH diagnostics collection timed out." }, 503);
  const panel = page.locator(".storage-view-candidate-panel");
  await expect(panel).toContainText("SSH diagnostics collection timed out.");
  await expect(panel).not.toContainText("No unassigned drives");
  const list = page.locator("#setup-storage-view-candidates-list");
  expect(await list.evaluate(node => getComputedStyle(node, "::before").content)).not.toMatch(/no .*candidates/i);
  await expect(page.locator("#setup-storage-view-candidates-add-all-button")).toBeDisabled();
  const before = pending.candidates.length;
  await page.locator("#setup-storage-view-candidates-refresh-button").click();
  const retry = await newTargetCandidate(pending, before, "system-a", "node-a");
  await retry.respond({ ok: true, system_id: "system-a", candidates: [] });
  await expect(panel).toContainText("No unassigned drives");
  await expect(panel).not.toContainText("timed out");
});

async function save(page, pending) {
  const index = pending.saves.length;
  await page.locator("#setup-create-button").click();
  await expect.poll(() => pending.saves.length).toBe(index + 1);
  return pending.saves[index];
}
async function acknowledge(request) {
  await request.respond({ ok: true, updated_existing: true, system: { id: request.body.system_id, label: request.body.label }, systems });
}
async function finished(page) { await expect(page.locator("#setup-create-button")).toBeEnabled(); }
async function expectDiscard(page, target = "Synthetic A") {
  await page.locator("#existing-system-reset-button").click();
  const dialog = page.locator("#backup-unpaused-restore-dialog");
  await expect(dialog).toBeVisible();
  await expect(page.locator("#backup-unpaused-restore-risk")).toHaveText(`Discard unsaved changes to ${target}?`);
  await expect(page.locator("#backup-unpaused-restore-cancel")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();
  await expect(page.locator("#existing-system-reset-button")).toBeFocused();
}
function clean(pending) { expect(pending.errors).toEqual([]); expect(pending.unexpected).toEqual([]); }
function candidate(target, device = "sda") {
  return { candidate_id: `candidate-${target}`, label: `Synthetic candidate ${target}`, device_names: [device], recommended_binding: { device_names: [device], serials: [], pcie_addresses: [] } };
}
async function candidateResponse(request, device = "sda") {
  await request.respond({ system_id: request.system, target_system_id: request.target, candidates: [candidate(request.target, device)] });
}

test("the real config writer preserves an implicit SSH path until Password only is selected", async ({ page }, testInfo) => {
  const config = testInfo.outputPath("system.yaml");
  const configStep = (body) => JSON.parse(execFileSync(process.env.PYTHON || "python", ["-c", `
import json, os, sys, yaml
from pathlib import Path
from admin_service.route_support import serialize_systems
from app.config import load_settings
from app.models.domain import SystemSetupRequest
from app.services.system_setup import SystemSetupService
config = Path(sys.argv[1])
os.environ.clear()
os.environ["APP_CONFIG_PATH"] = str(config)
body = json.load(sys.stdin)
if body is None:
    config.write_text(yaml.safe_dump({"systems": [{"id": "box", "truenas": {"platform": "linux", "host": "box.example.test"},
        "ssh": {"enabled": True, "host": "box.example.test", "user": "reader"}}]}))
else:
    SystemSetupService(str(config)).save_system(SystemSetupRequest.model_validate(body))
print(json.dumps(serialize_systems(load_settings(create_directories=False))[0]))
`, config], { cwd: root, input: JSON.stringify(body), encoding: "utf8" }));
  const state = { systems: [configStep(null)], default_system_id: "box", ssh_keys: [] };
  const reads = require("./ui-crawl/transport").fixtureHandler({ pages: { "admin:/": renderFixture(state) }, api: {
    "admin:/api/admin/state": state, "admin:/api/admin/ssh-keys": { keys: [] },
    "admin:/api/admin/history/orphaned": { orphaned_systems: [] }, "admin:/api/admin/history/failed-disks": { history: true, disks: [], more: false, counted: 0 }, "admin:/api/admin/backups": { artifacts: [] },
    "admin:/api/admin/storage-views/live-enclosures": { enclosures: [] }, "admin:/api/admin/storage-views/candidates": { candidates: [] },
  } });
  await page.route("**/*", route => {
    const url = new URL(route.request().url());
    if (url.origin !== "https://admin.example.test") return route.abort();
    return reads(route, { method: route.request().method(), url, service: "admin" });
  });
  await page.goto("https://admin.example.test/");
  await page.locator('[data-existing-system-id="box"]').click();
  await expect(page.locator("#setup-ssh-key-help")).toContainText("No key selected");
  await expect(page.locator("#setup-ssh-key-path")).toHaveValue("");
  await page.locator("#setup-system-label").fill("Renamed");
  for (const passwordOnly of [false, true]) {
    if (passwordOnly) {
      await page.locator("#setup-ssh-key-mode").selectOption("none");
      await page.locator("#setup-ssh-password").fill("synthetic-login");
    }
    const posted = page.waitForRequest(r => r.method() === "POST" && r.url().endsWith("/api/admin/system-setup"));
    await page.locator("#setup-create-button").click();
    const body = (await posted).postDataJSON();
    expect(body.ssh_key_path).toBe(passwordOnly ? "" : undefined);
    expect(configStep(body)).toMatchObject({ label: "Renamed", ssh_key_path: passwordOnly ? "" : "/run/ssh/id_truenas",
      ssh_key_path_explicit: passwordOnly });
  }
});

test("save acknowledgement retains later typing and its discard guard", async ({ page }) => {
  const pending = await openFixture(page);
  await page.locator("#setup-system-label").fill("Submitted A");
  const request = await save(page, pending);
  await page.locator("#setup-system-label").fill("Later A");
  await acknowledge(request);
  await finished(page);
  await expect(page.locator("#setup-system-label")).toHaveValue("Later A");
  await expectDiscard(page);
  expect(await warns(page)).toBe(true);
  await page.locator("#setup-system-label").fill("Submitted A");
  expect(await warns(page)).toBe(false);
  expect(pending.states).toBe(1);
  clean(pending);
});

test("A completion cannot rebind B IDs, dirty protection or saved-secret context", async ({ page }) => {
  const pending = await openFixture(page);
  await page.locator("#setup-system-label").fill("Submitted A");
  const request = await save(page, pending);
  await page.locator('[data-existing-system-id="system-b"]').click();
  await expect(page.locator("#backup-unpaused-restore-dialog")).toBeVisible();
  await expect(page.locator("#backup-unpaused-restore-cancel")).toBeFocused();
  await page.locator("#backup-unpaused-restore-confirm").click();
  await page.locator("#setup-system-label").fill("Later B");
  await acknowledge(request);
  await finished(page);
  await expect(page.locator("#setup-system-id")).toHaveValue("system-b");
  await expect(page.locator("#existing-system-select")).toHaveValue("system-b");
  await expectDiscard(page, "Synthetic B");
  const b = await save(page, pending);
  expect(b.body.system_id).toBe("system-b");
  expect(b.body.replace_existing).toBe(true);
  expect(b.body.clone_source_system_id).toBe(null);
  expect(b.body.api_password).toBe(keep);
  await acknowledge(b);
  await finished(page);
  clean(pending);
});

test("A to B to A is a new editor generation even with identical submitted values", async ({ page }) => {
  const pending = await openFixture(page);
  const request = await save(page, pending);
  await page.locator('[data-existing-system-id="system-b"]').click();
  await page.locator('[data-existing-system-id="system-a"]').click();
  await page.locator("#setup-system-label").fill("Transient edit");
  await page.locator("#setup-system-label").fill("Synthetic A");
  await acknowledge(request);
  await finished(page);
  await expectDiscard(page);
  clean(pending);
});

test("unchanged save acknowledges its draft; rejected save and retry keep existing outcome behavior", async ({ page }) => {
  const pending = await openFixture(page);
  await page.locator("#setup-system-label").fill("Draft A");
  const rejected = await save(page, pending);
  await rejected.respond({ detail: "Synthetic refusal" }, 409);
  await finished(page);
  await expect(page.locator("#setup-result")).toContainText("failed");
  await expectDiscard(page);
  const accepted = await save(page, pending);
  await acknowledge(accepted);
  await finished(page);
  await page.locator("#existing-system-reset-button").click();
  await expect(page.locator("#backup-unpaused-restore-dialog")).toBeHidden();
  await expect(page.locator("#setup-system-id")).toHaveValue("");
  clean(pending);
});

for (const queued of [false, true]) {
// #1007: the queued case reproduces the pre-#1003 stale A render without
// waiting for B discovery first, so request-selection repair cannot hide it.
test(`target switch ${queued ? "queued" : "settled"} fences delayed A and disables actions until B is loaded`, async ({ page }) => {
  const pending = await openFixture(page);
  const a = pending.initialCandidate;
  expect(a.target).toBe("node-a");
  const before = pending.candidates.length;
  if (queued) await changeStorageField(page, "setup-storage-view-target-system", "node-b");
  else await page.locator("#setup-storage-view-target-system").selectOption("node-b");
  const staleResponse = page.waitForResponse((r) => r.request() === a.request);
  await candidateResponse(a);
  await (await staleResponse).finished();
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await expect(page.locator("#setup-storage-view-candidates-list")).not.toContainText("Synthetic candidate node-a");
  await expect(page.locator("#setup-storage-view-candidates-add-all-button")).toBeDisabled();
  const b = await newTargetCandidate(pending, before, "system-a", "node-b");
  expect(b.target).toBe("node-b");
  await candidateResponse(b, "sdb");
  await page.locator('[data-storage-view-candidate-id="candidate-node-b"]').click();
  await expect(page.locator("#setup-storage-view-device-names")).toHaveValue("sdb");
  await expect(page.locator("#setup-storage-view-target-system")).toHaveValue("node-b");
  const request = await save(page, pending);
  expect(request.body.storage_views[0].binding.device_names).toEqual(["sdb"]);
  expect(request.body.storage_views[0].binding.target_system_id).toBe("node-b");
  await acknowledge(request);
  await finished(page);
  clean(pending);
});

}

// Queue through the shipping delegated callback and edit in the same task.
// Waiting for a paint here would remove the input/render interleaving under test.
async function changeStorageField(page, id, value, { queued = true, viewId = "view-a", checkbox = false } = {}) {
  return page.evaluate(({ id, value, queued, viewId, checkbox }) => {
    if (queued) document.querySelector(`[data-storage-view-id="${viewId}"]`).click();
    const field = document.getElementById(id);
    if (checkbox) field.checked = value;
    else field.value = value;
    field.dispatchEvent(new Event("change", { bubbles: true }));
    return checkbox ? field.checked : field.value;
  }, { id, value, queued, viewId, checkbox });
}

for (const queued of [true, false]) {
  test(`input/render target ${queued ? "queued" : "settled"} retains B through late A and submits B/sdb`, async ({ page }) => {
    const p = await openFixture(page);
    const a = p.initialCandidate;
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    const before = p.candidates.length;
    expect(await changeStorageField(page, "setup-storage-view-target-system", "node-b", { queued })).toBe("node-b");
    const b = await newTargetCandidate(p, before, "system-a", "node-b");
    const response = page.waitForResponse(r => r.request() === a.request);
    await candidateResponse(a);
    await (await response).finished();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await expect(page.locator("#setup-storage-view-target-system")).toHaveValue("node-b");
    await expect(page.locator("#setup-storage-view-candidates-list")).not.toContainText("Synthetic candidate node-a");
    await expect(page.locator("#setup-storage-view-candidates-add-all-button")).toBeDisabled();
    await candidateResponse(b, "sdb");
    await page.locator("#setup-storage-view-candidates-add-all-button").click();
    const r = await save(page, p);
    expect(r.body.storage_views[0].binding.target_system_id).toBe("node-b");
    expect(r.body.storage_views[0].binding.device_names).toEqual(["sdb"]);
    await acknowledge(r); await finished(page); clean(p);
  });
}

for (const [field, value, property, checkbox] of [
  ["label", "Edited view", v => v.label, false],
  ["device-names", "sdb", v => v.binding.device_names.join(","), false],
  ["binding-mode", "auto", v => v.binding.mode, false],
  ["enabled", false, v => v.enabled, true],
  ["show-main", false, v => v.render.show_in_main_ui, true],
  ["collapsed", true, v => v.render.default_collapsed, true],
]) {
  test(`input/render queued ${field} survives repaint and real save`, async ({ page }) => {
    const p = await openFixture(page);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    expect(await changeStorageField(page, `setup-storage-view-${field}`, value, { checkbox })).toBe(value);
    const r = await save(page, p);
    expect(property(r.body.storage_views[0])).toBe(value);
    await acknowledge(r); await finished(page); clean(p);
  });
}

test("input/render genuine view switch cannot copy the old editor into the new view", async ({ page }) => {
  const p = await openFixture(page);
  const a = p.initialCandidate;
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const before = p.candidates.length;
  // B owns selection, while the rendered inputs still belong to A.
  await changeStorageField(page, "setup-storage-view-label", "Stale A text", { viewId: "view-b" });
  await expect(page.locator("#setup-storage-view-label")).toHaveValue("view-b");
  await expect(page.locator("#setup-storage-view-target-system")).toHaveValue("node-b");
  const b = await newTargetCandidate(p, before, "system-a", "node-b");
  await candidateResponse(b, "sdb");
  await expect(page.locator('[data-storage-view-candidate-id="candidate-node-b"]')).toBeEnabled();
  const response = page.waitForResponse(r => r.request() === a.request);
  await candidateResponse(a); await (await response).finished();
  await page.locator("#setup-storage-view-candidates-add-all-button").click();
  const r = await save(page, p);
  expect(r.body.storage_views.map(v => v.label)).toEqual(["view-a", "view-b"]);
  expect(r.body.storage_views.map(v => v.binding.target_system_id)).toEqual(["node-a", "node-b"]);
  expect(r.body.storage_views.map(v => v.binding.device_names)).toEqual([[], ["sdb"]]);
  await acknowledge(r); await finished(page); clean(p);
});

for (const next of ["rename", "system switch"]) {
  test(`input/render ${next} preserves editor ownership before paint`, async ({ page }) => {
    const p = await openFixture(page);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await page.evaluate(next => {
      if (next === "rename") {
        document.querySelector('[data-storage-view-id="view-a"]').click();
        const id = document.querySelector("#setup-storage-view-id");
        id.value = "renamed-view";
        id.dispatchEvent(new Event("change", { bubbles: true }));
      } else document.querySelector('[data-existing-system-id="system-b"]').click();
      const label = document.querySelector("#setup-storage-view-label");
      label.value = "Later label";
      label.dispatchEvent(new Event("change", { bubbles: true }));
    }, next);
    const r = await save(page, p);
    expect(r.body.system_id).toBe(next === "rename" ? "system-a" : "system-b");
    expect(r.body.storage_views[0].id).toBe(next === "rename" ? "renamed-view" : "view-a");
    expect(r.body.storage_views[0].label).toBe(next === "rename" ? "Later label" : "view-a");
    expect(r.body.storage_views[1].label).toBe("view-b");
    await acknowledge(r); await finished(page); clean(p);
  });
}

for (const [field, value, checkbox] of [["label", "After platform", false], ["enabled", false, true]]) {
  test(`model/input platform binding then ${field} retains members and new input`, async ({ page }) => {
    const p = await openFixture(page, { platformBindings: true });
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    const immediate = await page.evaluate(({ field, value, checkbox }) => {
      const platform = document.querySelector("#setup-platform");
      platform.value = "esxi";
      platform.dispatchEvent(new Event("change", { bubbles: true }));
      const control = document.getElementById(`setup-storage-view-${field}`);
      if (checkbox) control.checked = value;
      else control.value = value;
      control.dispatchEvent(new Event("change", { bubbles: true }));
      return checkbox ? control.checked : control.value;
    }, { field, value, checkbox });
    expect(immediate).toBe(value);
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await expect(page.locator("#setup-storage-view-device-names")).toHaveValue("synthetic-esxi-member");
    const r = await save(page, p);
    expect(r.body.platform).toBe("esxi");
    expect(r.body.storage_views[0].binding.device_names).toEqual(["synthetic-esxi-member"]);
    expect(r.body.storage_views[0][field]).toBe(value);
    await acknowledge(r); await finished(page); clean(p);
  });
}

for (const action of ["one", "all"]) {
  for (const [field, value, checkbox] of [["label", "After candidate", false], ["enabled", false, true], ["binding-mode", "hybrid", false], ["id", "after-candidate", false]]) {
    test(`model/input candidate ${action} then ${field} retains binding and new input`, async ({ page }) => {
      const p = await openFixture(page);
      await candidateResponse(p.initialCandidate, "sdb");
      await expect(page.locator('[data-storage-view-candidate-id="candidate-node-a"]')).toBeEnabled();
      const immediate = await page.evaluate(({ action, field, value, checkbox }) => {
        document.querySelector(action === "one"
          ? '[data-storage-view-candidate-id="candidate-node-a"]'
          : "#setup-storage-view-candidates-add-all-button").click();
        const control = document.getElementById(`setup-storage-view-${field}`);
        if (checkbox) control.checked = value;
        else control.value = value;
        control.dispatchEvent(new Event("change", { bubbles: true }));
        return checkbox ? control.checked : control.value;
      }, { action, field, value, checkbox });
      expect(immediate).toBe(value);
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      await expect(page.locator("#setup-storage-view-device-names")).toHaveValue("sdb");
      const r = await save(page, p);
      expect(r.body.storage_views[0].binding.device_names).toEqual(["sdb"]);
      expect(r.body.storage_views[0].binding.target_system_id).toBe("node-a");
      const saved = r.body.storage_views[0];
      expect(field === "binding-mode" ? saved.binding.mode : saved[field]).toBe(value);
      expect(saved.binding.serials).toEqual([]);
      expect(saved.binding.pcie_addresses).toEqual([]);
      await acknowledge(r); await finished(page); clean(p);
    });
  }
}

test("model/input consumed edit then candidate and raw draft retain both model delta and new controls", async ({ page }) => {
  const p = await openFixture(page);
  await candidateResponse(p.initialCandidate, "sdb");
  await expect(page.locator('[data-storage-view-candidate-id="candidate-node-a"]')).toBeEnabled();
  await page.evaluate(() => {
    const devices = document.querySelector("#setup-storage-view-device-names");
    devices.value = "sdc";
    devices.dispatchEvent(new Event("change", { bubbles: true }));
    document.querySelector('[data-storage-view-candidate-id="candidate-node-a"]').click();
    const label = document.querySelector("#setup-storage-view-label");
    label.value = "Raw newer draft";
    label.dispatchEvent(new Event("input", { bubbles: true }));
    const enabled = document.querySelector("#setup-storage-view-enabled");
    enabled.checked = false;
    enabled.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  const r = await save(page, p);
  expect(r.body.storage_views[0].binding.device_names).toEqual(["sdc", "sdb"]);
  expect(r.body.storage_views[0].label).toBe("Raw newer draft");
  expect(r.body.storage_views[0].enabled).toBe(false);
  await acknowledge(r); await finished(page); clean(p);
});

test("loaded HA views with shared device names keep Add Hints and Add all target-local", async ({ page }) => {
  const pending = await openFixture(page);
  await candidateResponse(pending.initialCandidate);
  await page.locator('[data-storage-view-candidate-id="candidate-node-a"]').click();
  await expect(page.locator("#setup-storage-view-device-names")).toHaveValue("sda");
  let before = pending.candidates.length;
  await page.locator('[data-storage-view-id="view-b"]').click();
  await expect(page.locator("#setup-storage-view-target-system")).toHaveValue("node-b");
  await expect(page.locator("#setup-storage-view-candidates-add-all-button")).toBeDisabled();
  await candidateResponse(await newTargetCandidate(pending, before, "system-a", "node-b"));
  await expect(page.locator('[data-storage-view-candidate-id="candidate-node-b"]')).toBeEnabled();
  await page.locator("#setup-storage-view-candidates-add-all-button").click();
  await expect(page.locator("#setup-storage-view-device-names")).toHaveValue("sda");
  before = pending.candidates.length;
  await page.locator('[data-storage-view-id="view-a"]').click();
  await candidateResponse(await newTargetCandidate(pending, before, "system-a", "node-a"));
  await expect(page.locator('[data-storage-view-candidate-id="candidate-node-a"]')).toBeDisabled();
  const request = await save(page, pending);
  expect(request.body.storage_views.map((item) => item.binding.target_system_id)).toEqual(["node-a", "node-b"]);
  expect(request.body.storage_views.map((item) => item.binding.device_names)).toEqual([["sda"], ["sda"]]);
  await acknowledge(request);
  await finished(page);
  clean(pending);
});

test("refresh pending and failed discovery cannot apply previously loaded hints", async ({ page }) => {
  const pending = await openFixture(page);
  await candidateResponse(pending.initialCandidate);
  await expect(page.locator('[data-storage-view-candidate-id="candidate-node-a"]')).toBeEnabled();
  let before = pending.candidates.length;
  await page.evaluate(() => {
    // Old nodes can still be visible before the queued paint. Both registered
    // handlers must refuse them immediately, not just disable the next render.
    document.querySelector("#setup-storage-view-candidates-refresh-button").click();
    document.querySelector('[data-storage-view-candidate-id="candidate-node-a"]').click();
    document.querySelector("#setup-storage-view-candidates-add-all-button").dispatchEvent(new MouseEvent("click", { bubbles: true }));
  });
  await expect(page.locator("#setup-storage-view-candidates-add-all-button")).toBeDisabled();
  await expect(page.locator("#setup-storage-view-device-names")).toHaveValue("");
  const rejected = await newTargetCandidate(pending, before, "system-a", "node-a");
  await rejected.respond({ detail: "Synthetic unavailable" }, 503);
  await expect(page.locator("#admin-status-banner")).toContainText("Unable to load");
  await expect(page.locator("#setup-storage-view-candidates-add-all-button")).toBeDisabled();
  before = pending.candidates.length;
  await page.locator("#setup-storage-view-candidates-refresh-button").click();
  await candidateResponse(await newTargetCandidate(pending, before, "system-a", "node-a"));
  await page.locator("#setup-storage-view-candidates-add-all-button").click();
  await expect(page.locator("#setup-storage-view-device-names")).toHaveValue("sda");
  clean(pending);
});

test("leaving and returning without edits does not let an old save replace the new visit result", async ({ page }) => {
  const pending = await openFixture(page);
  const request = await save(page, pending);
  await page.locator('[data-existing-system-id="system-b"]').click();
  await page.locator('[data-existing-system-id="system-a"]').click();
  const result = await page.locator("#setup-result").textContent();
  await acknowledge(request);
  await finished(page);
  await expect(page.locator("#setup-result")).toHaveText(result);
  clean(pending);
});

test("typing back to submitted value is still a later draft revision", async ({ page }) => {
  const pending = await openFixture(page);
  const request = await save(page, pending);
  await page.locator("#setup-system-label").fill("Temporary");
  await page.locator("#setup-system-label").fill("Synthetic A");
  await acknowledge(request);
  await finished(page);
  await expectDiscard(page);
  clean(pending);
});

test("candidate button edits after dispatch remain dirty despite no input event", async ({ page }) => {
  const pending = await openFixture(page);
  await candidateResponse(pending.initialCandidate);
  await expect(page.locator("#setup-storage-view-candidates-add-all-button")).toBeEnabled();
  const request = await save(page, pending);
  await page.locator("#setup-storage-view-candidates-add-all-button").click();
  await acknowledge(request);
  await finished(page);
  await expect(page.locator("#setup-storage-view-device-names")).toHaveValue("sda");
  await expectDiscard(page);
  clean(pending);
});

for (const action of ["add", "remove", "duplicate", "move-down"]) {
  test(`storage-view ${action} after save dispatch remains an unacknowledged draft`, async ({ page }) => {
    const pending = await openFixture(page);
    if (action === "add") await page.locator("#setup-storage-view-template").selectOption("synthetic-manual");
    const request = await save(page, pending);
    await page.locator(`#setup-storage-view-${action}-button`).click();
    await acknowledge(request);
    await finished(page);
    await expectDiscard(page);
    clean(pending);
  });
}

test("rapid view A to B to A invalidates discovery before the queued paint", async ({ page }) => {
  const pending = await openFixture(page);
  const old = pending.initialCandidate;
  const before = pending.candidates.length;
  await page.evaluate(() => {
    document.querySelector('[data-storage-view-id="view-b"]').click();
    document.querySelector('[data-storage-view-id="view-a"]').click();
  });
  const current = await newTargetCandidate(pending, before, "system-a", "node-a");
  const response = page.waitForResponse((r) => r.request() === old.request);
  await candidateResponse(old, "sda");
  await (await response).finished();
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await expect(page.locator("#setup-storage-view-candidates-add-all-button")).toBeDisabled();
  await expect(page.locator("#setup-storage-view-candidates-list")).toBeEmpty();
  await candidateResponse(current, "sdb");
  await page.locator("#setup-storage-view-candidates-add-all-button").click();
  await expect(page.locator("#setup-storage-view-device-names")).toHaveValue("sdb");
  clean(pending);
});

test("late target failure cannot clear the newer target candidates or publish its error", async ({ page }) => {
  const pending = await openFixture(page);
  const a = pending.initialCandidate;
  const before = pending.candidates.length;
  await page.locator("#setup-storage-view-target-system").selectOption("node-b");
  const b = await newTargetCandidate(pending, before, "system-a", "node-b");
  await candidateResponse(b, "sdb");
  await expect(page.locator('[data-storage-view-candidate-id="candidate-node-b"]')).toBeEnabled();
  const response = page.waitForResponse((r) => r.request() === a.request);
  await a.respond({ detail: "Synthetic stale target failure" }, 503);
  await (await response).finished();
  // Drain browser promise work and scheduled rendering, not a fixed sleep.
  await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await expect(page.locator("#admin-status-banner")).not.toContainText("Synthetic stale target failure");
  await expect(page.locator('[data-storage-view-candidate-id="candidate-node-b"]')).toBeEnabled();
  await page.locator("#setup-storage-view-candidates-add-all-button").click();
  await expect(page.locator("#setup-storage-view-device-names")).toHaveValue("sdb");
  clean(pending);
});

// #842 successor corrections to inherited #745 transport and restore behavior.
for (const online of [true, false]) {
  test(`local request ignores advisory online=${online}`, async ({ page }) => {
    const p = await openFixture(page);
    await page.evaluate(value => Object.defineProperty(navigator, "onLine", { configurable: true, get: () => value }), online);
    const before = p.states;
    await page.locator("#refresh-state-button").click();
    await expect.poll(() => p.states).toBe(before + 1);
    await expect(page.locator("#refresh-state-button")).toBeEnabled();
    const request = await save(page, p);
    await acknowledge(request); await finished(page);
    expect(p.saves).toHaveLength(1);
    await expectCleanReset(page); clean(p);
  });

  test(`failed dispatched save online=${online} stays unknown without automatic retry`, async ({ page }) => {
    const p = await openFixture(page);
    let calls = 0;
    await page.route("**/api/admin/system-setup", route => { calls++; return route.abort("connectionrefused"); });
    await page.evaluate(value => Object.defineProperty(navigator, "onLine", { configurable: true, get: () => value }), online);
    await page.locator("#setup-system-label").fill("Retained draft");
    await page.locator("#setup-create-button").click();
    await expect(page.locator("#setup-result")).toContainText("outcome is unknown");
    await finished(page);
    expect(calls).toBe(1);
    await expect(page.locator("#setup-system-label")).toHaveValue("Retained draft");
    await expectDiscard(page); clean(p);
  });
}

const restoredResult = { ok: true, systems: [], default_system_id: null, restored_paths: [],
  restored_history_database: false, stopped_containers: [], restarted_containers: [], restart_failures: {} };

function warns(page) {
  return page.evaluate(() => !window.dispatchEvent(new Event("beforeunload", { cancelable: true })));
}

test("unload follows the current system values even after reverting an edit", async ({ page }) => {
  const p = await openFixture(page);
  const system = page.locator("#setup-system-label");
  expect(await warns(page)).toBe(false);
  await system.fill("Draft");
  expect(await warns(page)).toBe(true);
  await system.fill("Synthetic A");
  expect(await warns(page)).toBe(false);
  const secret = page.locator("#setup-api-password");
  await secret.fill("synthetic");
  expect(await warns(page)).toBe(true);
  await secret.fill("");
  expect(await warns(page)).toBe(false);
  // Text that still has the focus, and commands, which are never kept a second time.
  for (const id of ["#setup-storage-view-label", "#setup-ssh-commands"]) {
    const field = page.locator(id), before = await field.inputValue();
    // The commands are hidden while SSH is off, so type without looking.
    const type = (text) => field.evaluate((box, value) => { box.value = value; box.dispatchEvent(new Event("input", { bubbles: true })); }, text);
    await type(`${before} typed`);
    expect(await warns(page), id).toBe(true);
    await type(before);
    expect(await warns(page), id).toBe(false);
  }
  clean(p);
});

test("an earlier layout save acknowledges only the submitted values", async ({ page }) => {
  const p = await openFixture(page);
  await page.locator("[data-admin-view-button=builder]").click();
  await page.locator("#profile-builder-load-button").click();
  await page.locator("#profile-builder-id").fill("custom-example");
  const label = page.locator("#profile-builder-label");
  await label.fill("Submitted");
  p.holdState = true;
  await page.locator("#profile-builder-save-button").click();
  await expect.poll(() => p.edits.length).toBe(1);
  expect(p.edits[0].body.label).toBe("Submitted");
  await label.fill("Later");
  await p.edits[0].respond({ ok: true, profile: p.edits[0].body, profiles: [] });
  await expect.poll(() => p.heldStates.length).toBe(1);
  await p.heldStates[0].respond({}, 503);
  await expect(label).toHaveValue("Later");
  expect(await warns(page)).toBe(true);
  await label.fill("Submitted");
  expect(await warns(page)).toBe(false);
  clean(p);
});

test("a decided restore does not silence new edits made with Duplicate", async ({ page }) => {
  const p = await openFixture(page);
  await page.locator("#setup-system-label").fill("Draft");
  await dispatchRestore(page, p);
  await page.getByRole("button", { name: "Close", exact: true }).click();
  await p.restores[0].respond(restoredResult);
  await expect.poll(() => p.lists).toBe(2);
  await page.locator('[data-admin-view-button="operations"]').click();
  expect(await warns(page)).toBe(false);
  await page.locator("#setup-storage-view-duplicate-button").click();
  await expect(page.locator("[data-storage-view-id]")).toHaveCount(3);
  expect(await warns(page)).toBe(true);
  clean(p);
});

async function dispatchRestore(page, p) {
  await page.locator('[data-admin-view-button="backups"]').click();
  await page.locator('[data-backup-action="restore"][data-backup-id="first"]').click();
  await page.locator('[data-backup-action="restore-inspect"]').click();
  await page.locator('[data-backup-action="restore-import"]').click();
  await expect.poll(() => p.restores.length).toBe(1);
  expect(p.restores[0].headers["x-backup-inspection-receipt"]).toBe("synthetic-receipt-1");
}

for (const mode of ["open", "closed", "successor", "new draft", "refresh pending target switch"]) {
  test(`dispatched restore ${mode} refreshes global state without stealing ownership`, async ({ page }) => {
    const p = await openFixture(page);
    await dispatchRestore(page, p);
    const before = { states: p.states, lists: p.lists };
    if (mode !== "open") await page.getByRole("button", { name: "Close", exact: true }).click();
    if (mode === "successor") {
      await page.locator('[data-backup-action="restore"][data-backup-id="second"]').click();
      await page.locator('[data-backup-action="restore-inspect"]').click();
      await expect(page.locator('[data-backup-action="restore-import"]')).toBeVisible();
    }
    const dialogText = await page.locator("#backup-library-dialog").textContent();
    const bannerText = await page.locator("#admin-status-banner").textContent();
    if (mode === "new draft" || mode === "refresh pending target switch") {
      await page.locator('[data-admin-view-button="operations"]').click();
      await page.locator("#setup-system-label").fill("Retained restore draft");
      p.holdState = mode === "refresh pending target switch";
    }
    p.state.systems = p.state.systems.map(s => ({ ...s, label: `Restored ${s.id}` }));
    await p.restores[0].respond(restoredResult);
    await expect.poll(() => p.states).toBe(before.states + 1);
    if (p.holdState) {
      await expect.poll(() => p.heldStates.length).toBe(1);
      await page.locator('[data-existing-system-id="system-b"]').click();
      await expect(page.locator("#backup-unpaused-restore-dialog")).toBeVisible();
      await page.locator("#backup-unpaused-restore-confirm").click();
      await page.locator('[data-storage-view-id="view-b"]').click();
      await page.locator("#setup-system-label").fill("Later B");
      p.holdState = false;
      await p.heldStates[0].respond(p.state);
    }
    await expect.poll(() => p.lists).toBe(before.lists + 1);
    await expect(page.locator('[data-existing-system-id="system-a"]')).toContainText("Restored system-a");
    if (mode === "open") await expect(page.locator(".backup-dialog-result")).toContainText("Restored");
    else {
      await expect(page.locator("#backup-library-dialog")).toHaveText(dialogText);
      await expect(page.locator("#admin-status-banner")).toHaveText(bannerText);
      if (mode !== "successor") await expect(page.locator("#backup-library-dialog")).not.toBeVisible();
    }
    if (mode === "new draft" || mode === "refresh pending target switch") {
      const switched = mode === "refresh pending target switch";
      await expect(page.locator("#setup-system-id")).toHaveValue(switched ? "system-b" : "system-a");
      await expect(page.locator("#setup-system-label")).toHaveValue(switched ? "Later B" : "Retained restore draft");
      await expect(page.locator("#setup-storage-view-target-system")).toHaveValue(switched ? "node-b" : "node-a");
      await expectDiscard(page, switched ? "Restored system-b" : "Restored system-a");
      const request = await save(page, p);
      expect(request.body.api_password).toBe(keep);
      expect(request.body.storage_views.map(v => v.binding.target_system_id)).toEqual(["node-a", "node-b"]);
      await acknowledge(request); await finished(page);
    }
    if (mode === "successor") {
      // The successor's actual receipt must survive the stale first completion.
      await page.locator('[data-backup-action="restore-import"]').click();
      await expect.poll(() => p.restores.length).toBe(2);
      expect(p.restores[1].path).toContain("/second/");
      expect(p.restores[1].headers["x-backup-inspection-receipt"]).toBe("synthetic-receipt-2");
      await p.restores[1].respond(restoredResult);
      await expect(page.locator(".backup-dialog-result")).toContainText("Restored");
    } else expect(p.restores).toHaveLength(1);
    clean(p);
  });
}

test('failed old refresh cannot overwrite a newer decided restore banner', async ({page}) => {
  const p = await openFixture(page);
  await dispatchRestore(page, p);
  await page.getByRole('button', { name: 'Close', exact: true }).click();
  p.holdState = true;
  await p.restores[0].respond(restoredResult);
  await expect.poll(() => p.heldStates.length).toBe(1);
  await page.locator('[data-backup-action="restore"][data-backup-id="second"]').click();
  await page.locator('[data-backup-action="restore-inspect"]').click();
  await expect(page.locator('[data-backup-action="restore-import"]')).toBeVisible();
  await page.locator('[data-backup-action="restore-import"]').click();
  await expect.poll(() => p.restores.length).toBe(2);
  expect(p.restores[1].headers['x-backup-inspection-receipt']).toBe('synthetic-receipt-2');
  await p.restores[1].respond(restoredResult);
  await expect(page.locator('#admin-status-banner')).toHaveText('Backup restored.');
  await expect(page.locator('.backup-dialog-result')).toContainText('Restored');
  const newerBanner = await page.locator('#admin-status-banner').textContent();
  // Release the older restore's quiet state read only after the second restore is decided.
  p.holdState = false;
  await p.heldStates[0].respond({detail: 'Synthetic older refresh failure'}, 503);
  await expect.poll(() => p.states).toBe(2);
  await expect(page.locator('#refresh-state-button')).toBeEnabled();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  expect(p.restores).toHaveLength(2);
  clean(p);
  await expect(page.locator('#admin-status-banner')).toHaveText(newerBanner);
});



// #842-TERMINAL-1: a refresh must keep its caller's notification ownership,
// including while waiting behind another refresh. All requests remain synthetic.
async function closedRestoreRefresh(page, p) {
  await dispatchRestore(page, p);
  await page.getByRole("button", { name: "Close", exact: true }).click();
  p.holdState = true;
  await p.restores[0].respond(restoredResult);
  await expect.poll(() => p.heldStates.length).toBe(1);
}
async function secondRestore(page, p) {
  await page.locator('[data-backup-action="restore"][data-backup-id="second"]').click();
  await page.locator('[data-backup-action="restore-inspect"]').click();
  await page.locator('[data-backup-action="restore-import"]').click();
  await expect.poll(() => p.restores.length).toBe(2);
  expect(p.restores[1].headers["x-backup-inspection-receipt"]).toBe("synthetic-receipt-2");
}
async function failHeldRefresh(page, p, index = 0) {
  const response = page.waitForResponse(r => r.url().endsWith("/api/admin/state") && r.status() === 503);
  await p.heldStates[index].respond({ detail: "Synthetic older refresh failure" }, 503);
  await response;
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
}

for (const successor of ["pending restore", "failed restore", "foreground refresh", "editor HA draft", "typing roundtrip"]) {
  test(`late refresh error retains ${successor} ownership`, async ({ page }) => {
    const p = await openFixture(page);
    await closedRestoreRefresh(page, p);
    const lists = p.lists;
    if (successor.includes("restore")) {
      await secondRestore(page, p);
      if (successor === "failed restore") {
        await p.restores[1].respond({ detail: "Synthetic newer restore refusal" }, 409);
        await expect(page.locator("#admin-status-banner")).toContainText("Synthetic newer restore refusal");
      }
    } else {
      await page.locator('[data-admin-view-button="operations"]').click();
      if (successor === "foreground refresh") await page.locator("#setup-inspect-tls-button").click();
      else if (successor === "editor HA draft") {
        await page.locator('[data-existing-system-id="system-b"]').click();
        await page.locator('[data-storage-view-id="view-b"]').click();
        await page.locator("#setup-system-label").fill("Later B draft");
      } else {
        await page.locator("#setup-system-label").fill("Temporary draft");
        await page.locator("#setup-system-label").fill("Synthetic A");
      }
      if (successor === "foreground refresh") await expect(page.locator("#admin-status-banner")).toContainText("Fetched the presented TLS certificate details");
    }
    const banner = await page.locator("#admin-status-banner").textContent();
    const dialog = await page.locator("#backup-library-dialog").textContent();
    p.holdState = false;
    await failHeldRefresh(page, p);
    await expect.poll(() => p.lists).toBe(lists + 1);
    await expect(page.locator("#refresh-state-button")).toBeEnabled();
    await expect(page.locator("#admin-status-banner")).toHaveText(banner);
    await expect(page.locator("#backup-library-dialog")).toHaveText(dialog);
    if (successor === "pending restore") {
      await expect(page.locator(".backup-dialog-result")).toContainText("Restoring...");
      await p.restores[1].respond(restoredResult);
      await expect(page.locator("#admin-status-banner")).toHaveText("Backup restored.");
      await expect.poll(() => p.states).toBe(2);
      await expect.poll(() => p.lists).toBe(lists + 2);
    } else if (successor === "editor HA draft" || successor === "typing roundtrip") {
      const changedSystem = successor === "editor HA draft";
      await expect(page.locator("#setup-system-id")).toHaveValue(changedSystem ? "system-b" : "system-a");
      await expect(page.locator("#setup-storage-view-target-system")).toHaveValue(changedSystem ? "node-b" : "node-a");
      await expectDiscard(page, changedSystem ? "Synthetic B" : "Synthetic A");
      const r = await save(page, p);
      expect(r.body.api_password).toBe(keep);
      expect(r.body.storage_views.map(v => v.binding.target_system_id)).toEqual(["node-a", "node-b"]);
      await acknowledge(r); await finished(page);
    }
    expect(p.restores.length).toBe(successor.includes("restore") ? 2 : 1);
    clean(p);
  });
}

test("current restore refresh failure stays observable without undoing its decided result", async ({ page }) => {
  const p = await openFixture(page);
  await dispatchRestore(page, p);
  const lists = p.lists;
  p.holdState = true;
  await p.restores[0].respond(restoredResult);
  await expect.poll(() => p.heldStates.length).toBe(1);
  await expect(page.locator("#admin-status-banner")).toHaveText("Backup restored.");
  await failHeldRefresh(page, p);
  await expect(page.locator("#admin-status-banner")).toHaveText("Backup restored, but the page could not refresh. Refresh to check the current settings and service status.");
  await expect(page.locator("#admin-status-banner")).toHaveClass(/is-error/);
  await expect(page.locator(".backup-dialog-result")).toContainText("Restored");
  await expect.poll(() => p.lists).toBe(lists + 1);
  await expect(page.locator("#refresh-state-button")).toBeEnabled();
  expect(p.restores).toHaveLength(1); clean(p);
});

test("current foreground refresh failure stays observable and can be refreshed explicitly", async ({ page }) => {
  const p = await openFixture(page);
  p.holdState = true;
  await page.locator("#refresh-state-button").click();
  await expect.poll(() => p.heldStates.length).toBe(1);
  await failHeldRefresh(page, p);
  await expect(page.locator("#admin-status-banner")).toHaveText("Unable to refresh admin state: Synthetic older refresh failure");
  await expect(page.locator("#admin-status-banner")).toHaveClass(/is-error/);
  await expect(page.locator("#refresh-state-button")).toBeEnabled();
  expect(p.states).toBe(1);
  p.holdState = false;
  await page.locator("#refresh-state-button").click();
  await expect(page.locator("#admin-status-banner")).toHaveText("Refreshed.");
  expect(p.states).toBe(2); clean(p);
});

for (const laterAction of [false, true]) {
  test(`queued restore refresh error ${laterAction ? "cannot claim a later foreground result" : "reports the current restore owner"}`, async ({ page }) => {
    const p = await openFixture(page);
    await closedRestoreRefresh(page, p);
    const lists = p.lists;
    await secondRestore(page, p);
    await p.restores[1].respond(restoredResult);
    await expect(page.locator("#admin-status-banner")).toHaveText("Backup restored.");
    if (laterAction) {
      await page.getByRole("button", { name: "Close", exact: true }).click();
      await page.locator('[data-admin-view-button="operations"]').click();
      await page.locator("#setup-inspect-tls-button").click();
      await expect(page.locator("#admin-status-banner")).toContainText("Fetched the presented TLS certificate details");
    }
    const banner = await page.locator("#admin-status-banner").textContent();
    await failHeldRefresh(page, p);
    await expect.poll(() => p.heldStates.length).toBe(2);
    await expect(page.locator("#refresh-state-button")).toBeDisabled();
    await expect(page.locator("#admin-status-banner")).toHaveText(banner);
    await failHeldRefresh(page, p, 1);
    await expect(page.locator("#refresh-state-button")).toBeEnabled();
    await expect(page.locator("#admin-status-banner")).toHaveText(laterAction ? banner : "Backup restored, but the page could not refresh. Refresh to check the current settings and service status.");
    await expect.poll(() => p.lists).toBe(lists + 2);
    expect(p.states).toBe(2); expect(p.restores).toHaveLength(2); clean(p);
  });
}

for (const outcome of ["success", "failure"]) {
  test(`older foreground refresh ${outcome} cannot replace a newer restore result`, async ({ page }) => {
    const p = await openFixture(page);
    p.holdState = true;
    await page.locator("#refresh-state-button").click();
    await expect.poll(() => p.heldStates.length).toBe(1);
    await dispatchRestore(page, p);
    await p.restores[0].respond(restoredResult);
    await expect(page.locator("#admin-status-banner")).toHaveText("Backup restored.");
    p.holdState = false;
    if (outcome === "failure") await failHeldRefresh(page, p);
    else await p.heldStates[0].respond(p.state);
    await expect.poll(() => p.states).toBe(2);
    await expect(page.locator("#refresh-state-button")).toBeEnabled();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await expect(page.locator("#admin-status-banner")).toHaveText("Backup restored.");
    await expect(page.locator(".backup-dialog-result")).toContainText("Restored");
    expect(p.restores).toHaveLength(1); clean(p);
  });
}


test("late closed restore cannot silence the current queued restore refresh error", async ({ page }) => {
  const p = await openFixture(page);
  p.holdState = true;
  await page.locator("#refresh-state-button").click();
  await expect.poll(() => p.heldStates.length).toBe(1);
  await dispatchRestore(page, p);
  await page.getByRole("button", { name: "Close", exact: true }).click();
  await secondRestore(page, p);
  await p.restores[1].respond(restoredResult);
  await expect(page.locator("#admin-status-banner")).toHaveText("Backup restored.");
  // A finishes last, after B queued its refresh, but A no longer owns a dialog.
  await p.restores[0].respond(restoredResult);
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await p.heldStates[0].respond(p.state);
  await expect.poll(() => p.heldStates.length).toBe(2);
  await failHeldRefresh(page, p, 1);
  await expect(page.locator("#admin-status-banner")).toHaveText("Backup restored, but the page could not refresh. Refresh to check the current settings and service status.");
  await expect(page.locator(".backup-dialog-result")).toContainText("Restored");
  await expect(page.locator("#refresh-state-button")).toBeEnabled();
  expect(p.states).toBe(2); expect(p.restores).toHaveLength(2); clean(p);
});

for (const edit of ["editor", "HA target", "typing roundtrip", "programmatic profile"]) {
  test(`foreground refresh error cannot replace later ${edit} intent`, async ({ page }) => {
    const p = await openFixture(page);
    p.holdState = true;
    await page.locator("#refresh-state-button").click();
    await expect.poll(() => p.heldStates.length).toBe(1);
    if (edit === "editor") await page.locator('[data-existing-system-id="system-b"]').click();
    else if (edit === "HA target") await page.locator('[data-storage-view-id="view-b"]').click();
    else if (edit === "programmatic profile") await clickProfile(page);
    else {
      await page.locator("#setup-system-label").fill("Temporary draft");
      await page.locator("#setup-system-label").fill("Synthetic A");
    }
    const banner = await page.locator("#admin-status-banner").textContent();
    await failHeldRefresh(page, p);
    await expect(page.locator("#refresh-state-button")).toBeEnabled();
    await expect(page.locator("#admin-status-banner")).toHaveText(banner);
    await expect(page.locator("#setup-system-id")).toHaveValue(edit === "editor" ? "system-b" : "system-a");
    await expect(page.locator("#setup-storage-view-target-system")).toHaveValue(edit === "HA target" ? "node-b" : "node-a");
    if (["typing roundtrip", "programmatic profile"].includes(edit)) await expectDiscard(page);
    if (edit === "programmatic profile") await expect(page.locator("#setup-profile")).toHaveValue("synthetic-profile");
    expect(p.states).toBe(1); clean(p);
  });
}

// Independent ADM-DRAFT-R1 regressions and #693 controls.

for (const via of ['select','catalog']) {
 test(`profile ${via} mutation after save retains dirty protection`, async ({page}) => {
  const p=await openFixture(page);
  // Start dirty, so the issue is specifically acknowledgement clearing a later edit.
  await page.locator('#setup-system-label').fill('Submitted A');
  const r=await save(page,p);
  expect(r.body.default_profile_id).toBe(null);
  if(via==='select') await page.locator('#setup-profile').selectOption('synthetic-profile');
  else {
   await page.locator('[data-admin-view-button="builder"]').click();
   await page.locator('#profile-catalog [data-profile-id="synthetic-profile"]').click();
   await page.locator('[data-admin-view-button="operations"]').click();
  }
  await expect(page.locator('#setup-profile')).toHaveValue('synthetic-profile');
  await acknowledge(r); await finished(page);
  await expect(page.locator('#setup-profile')).toHaveValue('synthetic-profile');
  clean(p);
  await expectDiscard(page);
 });
}

test('TLS suggestion button after save retains dirty protection', async ({page}) => {
 const p=await openFixture(page);
 await page.locator('#setup-inspect-tls-button').click();
 await expect(page.locator('[data-tls-server-name="tls.example.test"]')).toBeVisible();
 await page.locator('#setup-system-label').fill('Submitted A');
 const r=await save(page,p);
 expect(r.body.tls_server_name).toBe('');
 await page.locator('[data-tls-server-name="tls.example.test"]').click();
 await expect(page.locator('#setup-tls-server-name')).toHaveValue('tls.example.test');
 await acknowledge(r); await finished(page);
 await expect(page.locator('#setup-tls-server-name')).toHaveValue('tls.example.test');
 clean(p); await expectDiscard(page);
});

for (const outcome of ['success','failure']) {
 test(`system A to B late candidate ${outcome} cannot overwrite B`, async ({page}) => {
  const p=await openFixture(page); const a=p.initialCandidate;
  const before=p.candidates.length;
  await page.locator('[data-existing-system-id="system-b"]').click();
  const b=await newTargetCandidate(p,before,'system-b','node-a'); await candidateResponse(b,'sdb');
  await expect(page.locator('[data-storage-view-candidate-id="candidate-node-a"]')).toBeEnabled();
  const response=page.waitForResponse(r=>r.request() === a.request);
  if(outcome==='success') await candidateResponse(a,'stale-device');
  else await a.respond({detail:'Synthetic stale system failure'},503);
  await (await response).finished();
  await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  await expect(page.locator('#setup-storage-view-candidates-list')).toContainText('sdb');
  await expect(page.locator('#setup-storage-view-candidates-list')).not.toContainText('stale-device');
  await page.locator('#setup-storage-view-candidates-add-all-button').click();
  const r=await save(page,p);
  expect(r.body.system_id).toBe('system-b');
  expect(r.body.storage_views[0].binding.device_names).toEqual(['sdb']);
  await acknowledge(r);await finished(page);clean(p);
 });
}

async function newTargetCandidate(pending, before, system, target) {
  const find = () => pending.candidates.slice(before).find((request) => request.system === system && request.target === target);
  await expect.poll(() => Boolean(find())).toBe(true);
  const request = find();
  expect(request.system).toBe(system);
  expect(request.target).toBe(target);
  return request;
}

async function expectFreshTargetBinding(page, pending) {
  await expect(page.locator('#setup-storage-view-target-system')).toHaveValue('node-a');
  const request = await save(page, pending);
  expect(request.body.system_id).toBe('system-a');
  const savedView = request.body.storage_views.find((storageView) => storageView.id === 'view-a');
  expect(savedView.binding.target_system_id).toBe('node-a');
  expect(savedView.binding.device_names).toEqual(['fresh-device']);
  await acknowledge(request);
  await finished(page);
}

test('rapid target A to B to A rejects old hints before paint',async ({page})=>{
 const p=await openFixture(page); await candidateResponse(p.initialCandidate);
 await expect(page.locator('[data-storage-view-candidate-id="candidate-node-a"]')).toBeEnabled();
 const before=p.candidates.length;
 await page.evaluate(()=>{
  const target=document.querySelector('#setup-storage-view-target-system');
  for(const value of ['node-b','node-a']) {target.value=value; target.dispatchEvent(new Event('change',{bubbles:true}));}
  document.querySelector('[data-storage-view-candidate-id="candidate-node-a"]')?.click();
  document.querySelector('#setup-storage-view-candidates-add-all-button').dispatchEvent(new MouseEvent('click',{bubbles:true}));
 });
 await expect(page.locator('#setup-storage-view-device-names')).toHaveValue('');
 const a=await newTargetCandidate(p,before,'system-a','node-a');
 await expect(page.locator('#setup-storage-view-target-system')).toHaveValue(a.target);
 await candidateResponse(a,'fresh-device');
 await page.locator('#setup-storage-view-candidates-add-all-button').click();
 await expect(page.locator('#setup-storage-view-device-names')).toHaveValue('fresh-device');
 await expectFreshTargetBinding(page,p);clean(p);
});


test('rapid target A to B to A ignores intermediate B while exact final A is pending',async ({page})=>{
 let holdFinalA=false, finalAHeld=false, releaseFinalA;
 const finalAGate=new Promise(resolve=>{releaseFinalA=resolve;});
 const p=await openFixture(page,{beforeCandidate:async url=>{
  if(holdFinalA&&url.searchParams.get('system_id')==='system-a'&&url.searchParams.get('target_system_id')==='node-a') {
   finalAHeld=true;await finalAGate;
  }
 }});
 try {
  await candidateResponse(p.initialCandidate);
  await expect(page.locator('[data-storage-view-candidate-id="candidate-node-a"]')).toBeEnabled();
  const before=p.candidates.length;holdFinalA=true;
  // Keep both changes and stale action attempts in one task, through shipping callbacks.
  await page.evaluate(()=>{
   const target=document.querySelector('#setup-storage-view-target-system');
   for(const value of ['node-b','node-a']) {target.value=value;target.dispatchEvent(new Event('change',{bubbles:true}));}
   document.querySelector('[data-storage-view-candidate-id="candidate-node-a"]')?.click();
   document.querySelector('#setup-storage-view-candidates-add-all-button').dispatchEvent(new MouseEvent('click',{bubbles:true}));
  });
  await expect(page.locator('#setup-storage-view-device-names')).toHaveValue('');
  const b=await newTargetCandidate(p,before,'system-a','node-b');
  await expect.poll(()=>finalAHeld).toBe(true);
  // The old count/array-tail selector would now choose B, not the final A owner.
  expect(p.candidates.slice(before).map(request=>[request.system,request.target])).toEqual([['system-a','node-b']]);
  expect(p.candidates[before]).toBe(b);
  // Exercise the selector while only B is observable. It must remain pending,
  // rather than claim B or reject before the exact final A is admitted.
  let selection = null;
  const finalA = newTargetCandidate(p,before,'system-a','node-a').then(
   request => { selection = { request }; }, error => { selection = { error }; }
  );
  await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  expect(selection).toBe(null);
  releaseFinalA();
  await finalA;
  expect(selection.error).toBeUndefined();
  const a=selection.request;
  expect(a).not.toBe(b);
  await expect(page.locator('#setup-storage-view-target-system')).toHaveValue(a.target);
  const response=page.waitForResponse(r=>r.request()===b.request);
  await candidateResponse(b,'stale-b-device');
  await (await response).finished();
  await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
  await expect(page.locator('#setup-storage-view-candidates-list')).not.toContainText('stale-b-device');
  await expect(page.locator('[data-storage-view-candidate-id]')).toHaveCount(0);
  await expect(page.locator('#setup-storage-view-candidates-add-all-button')).toBeDisabled();
  await expect(page.locator('#setup-storage-view-device-names')).toHaveValue('');
  await expect(page.locator('#setup-storage-view-target-system')).toHaveValue('node-a');
  await candidateResponse(a,'fresh-device');
  await expect(page.locator('#setup-storage-view-candidates-add-all-button')).toBeEnabled();
  await page.locator('#setup-storage-view-candidates-add-all-button').click();
  await expect(page.locator('#setup-storage-view-device-names')).toHaveValue('fresh-device');
  await expectFreshTargetBinding(page,p);clean(p);
 } finally {releaseFinalA();}
});

test('Reset to defaults button after save retains dirty protection', async ({page})=>{
 const p=await openFixture(page);
 await page.locator('#setup-ssh-enabled').check();
 await page.locator('#setup-ssh-key-mode').selectOption('none');
 await page.locator('#setup-ssh-commands').fill('synthetic-old-command');
 const r=await save(page,p);
 expect(r.body.ssh_commands).toEqual(['synthetic-old-command']);
 await page.locator('#setup-load-recommended-button').click();
 await expect(page.locator('#setup-ssh-commands')).toHaveValue('synthetic-read-only-command');
 await acknowledge(r); await finished(page);
 await expect(page.locator('#setup-ssh-commands')).toHaveValue('synthetic-read-only-command');
 clean(p); await expectDiscard(page);
});


async function expectCleanReset(page) {
  await page.locator("#existing-system-reset-button").click();
  await expect(page.locator("#backup-unpaused-restore-dialog")).toBeHidden();
  await expect(page.locator("#setup-system-id")).toHaveValue("");
}

async function clickProfile(page) {
  await page.locator('[data-admin-view-button="builder"]').click();
  await page.locator('#profile-catalog [data-profile-id="synthetic-profile"]').click();
  await page.locator('[data-admin-view-button="operations"]').click();
}

for (const action of ["catalog", "TLS suggestion", "recommended commands"]) {
  for (const changed of [false, true]) {
    test(`${action} ${changed ? "change and return" : "same value"} preserves acknowledgement ownership`, async ({page}) => {
      const p = await openFixture(page);
      let field, original, different, apply;
      if (action === "catalog") {
        field = page.locator("#setup-profile"); original = "synthetic-profile"; different = "";
        await field.selectOption(original);
        apply = () => clickProfile(page);
      } else if (action === "TLS suggestion") {
        field = page.locator("#setup-tls-server-name"); original = "tls.example.test"; different = "other.example.test";
        await page.locator("#setup-inspect-tls-button").click();
        // A late inspection for a changed certificate name is dropped (#737),
        // so let this one land before the name is typed.
        await expect(page.locator('[data-tls-server-name="tls.example.test"]')).toBeVisible();
        await field.fill(original);
        apply = () => page.locator('[data-tls-server-name="tls.example.test"]').click();
      } else {
        await page.locator("#setup-ssh-enabled").check();
        await page.locator("#setup-ssh-key-mode").selectOption("none");
        field = page.locator("#setup-ssh-commands"); original = "synthetic-read-only-command"; different = "synthetic-other-command";
        await field.fill(original);
        apply = () => page.locator("#setup-load-recommended-button").click();
      }
      const r = await save(page, p);
      if (changed) {
        if (action === "catalog") await field.selectOption(different);
        else await field.fill(different);
      }
      // The TLS suggestion for the already-selected value is disabled. Dispatch
      // its actual delegated click to prove even that defensive path is a no-op.
      if (action === "TLS suggestion" && !changed) {
        await page.locator('[data-tls-server-name="tls.example.test"]').dispatchEvent("click");
      } else await apply();
      await expect(field).toHaveValue(original);
      await acknowledge(r); await finished(page); clean(p);
      if (changed) await expectDiscard(page);
      else await expectCleanReset(page);
    });
  }
}

test("loaded selection and explicit discard establish clean generations, but new typing stays dirty", async ({page}) => {
  const p = await openFixture(page);
  await page.locator("#existing-system-select").selectOption("system-b");
  await page.locator('[data-storage-view-id="view-b"]').click();
  await expectCleanReset(page);
  await page.locator('[data-existing-system-id="system-a"]').click();
  await page.locator("#setup-system-label").fill("Submitted A");
  const r = await save(page, p);
  await page.locator("#existing-system-reset-button").click();
  await expect(page.locator("#backup-unpaused-restore-dialog")).toBeVisible();
  await page.locator("#backup-unpaused-restore-confirm").click();
  await page.locator('[data-existing-system-id="system-a"]').click();
  await acknowledge(r); await finished(page);
  await expectCleanReset(page);
  await page.locator('[data-existing-system-id="system-a"]').click();
  await page.locator("#setup-system-label").fill("New generation edit");
  await expectDiscard(page); clean(p);
});

async function enableBootstrap(page) {
  await page.locator("#setup-ssh-enabled").check();
  await page.locator("#setup-ssh-key-mode").selectOption("manual");
  await page.locator("#setup-ssh-key-path").fill("/synthetic/key");
  await page.locator("#setup-ssh-user").fill("reader");
  await page.locator("#setup-bootstrap-enabled").check();
  await page.locator("#setup-bootstrap-key-path").fill("/synthetic/setup-key");
}

test("Trust and Replace use the checked system even without a saved command list", async ({ page }) => {
  const pending = await openFixture(page);
  await enableBootstrap(page);
  const fingerprint = `SHA256:${"A".repeat(43)}`;
  const checks = [], writes = [];
  await page.route("**/api/admin/system-setup/preflight", (route) => {
    const request = route.request().postDataJSON();
    checks.push(request);
    const previous = checks.length === 1 ? null : `SHA256:${"B".repeat(43)}`;
    return route.fulfill({json: {ok: false, results: [{host: request.host, port: request.port,
      status: "fail", code: "host_key_rejected", guidance: `Verify ${fingerprint}`,
      fingerprint, previous_fingerprint: previous}]}});
  });
  await page.route("**/api/admin/ssh-keys/trust-host", (route) => {
    const request = route.request().postDataJSON();
    writes.push(request);
    return route.fulfill({json: {ok: true, action: request.action, fingerprint}});
  });
  for (const action of ["trust", "replace"]) {
    await page.locator("#setup-preflight-button").click();
    await page.locator(`#setup-${action}-host-key`).click();
    await expect(page.locator("#backup-unpaused-restore-dialog")).toBeVisible();
    await expect(page.locator("#backup-unpaused-restore-cancel")).toBeFocused();
    await page.locator("#backup-unpaused-restore-confirm").click();
    await expect(page.locator("#setup-preflight-result")).toContainText(`Saved ${fingerprint}`);
  }
  expect(writes.map((request) => request.action)).toEqual(["trust", "replace"]);
  for (const request of [...writes, ...checks]) expect(request.system_id).toBe("system-a");
  clean(pending);
});

test("preflight blocks setup for the checked host until a successful recheck", async ({ page }) => {
  const pending = await openFixture(page);
  await enableBootstrap(page);
  const check = page.locator("#setup-preflight-button");
  const setup = page.locator("#setup-bootstrap-button");
  const result = page.locator("#setup-preflight-result");
  const codes = ["platform_mismatch"];
  await page.route("**/api/admin/system-setup/preflight", (route) => {
    const {host} = route.request().postDataJSON();
    const code = codes.shift();
    const guidance = code ? `Remedy for ${code}` : "Account will be created";
    return route.fulfill({json: {ok: !code, results: [{host, status: code ? "fail" : "warn", code, guidance}]}});
  });
  await check.click();
  await expect(result).toContainText("Remedy for platform_mismatch");
  await expect(result).toContainText("node-a.example.test");
  await expect(setup).toBeDisabled();
  await check.click();
  await expect(result).toContainText("Account will be created");
  await expect(setup).toBeEnabled();
  const strict = page.locator("#setup-ssh-strict-host-key");
  for (const [code, enforce] of [["host_key_rejected", true], ["host_key_rejected", false], ["timeout", true]]) {
    await strict.setChecked(enforce);
    codes.push(code);
    await check.click();
    await expect(result).toContainText(`Remedy for ${code}`);
    if (code === "host_key_rejected") await expect(setup).toBeDisabled();
    else await expect(setup).toBeEnabled();
  }
  expect(pending.edits).toEqual([]);
  expect(pending.errors).toEqual([]);
});

for (const operation of ["trust", "import", "HA discovery", "key refresh", "key generation", "bootstrap", "custom profile", "profile removal refresh"]) {
  test(`${operation} programmatic values after dispatch remain dirty`, async ({page}) => {
    const p = await openFixture(page);
    if (["key refresh", "key generation", "bootstrap"].includes(operation)) {
      await page.locator("#setup-ssh-enabled").check();
      await page.locator("#setup-ssh-key-mode").selectOption("manual");
      await page.locator("#setup-ssh-key-path").fill("/synthetic/old-key");
      if (operation === "key refresh") {
        p.state.ssh_keys = [{ name: "synthetic-old", runtime_private_path: "/synthetic/old-key" }];
        await page.locator("#setup-ssh-key-mode").selectOption("reuse");
        await page.locator("#setup-refresh-keys-button").click();
        await expect(page.locator("#admin-status-banner")).toContainText("SSH key list refreshed");
        await page.locator("#setup-ssh-existing-key").selectOption("synthetic-old");
      }
      if (operation === "bootstrap") {
        await page.locator("#setup-ssh-user").fill("synthetic-before");
        await page.locator("#setup-bootstrap-enabled").check();
        await page.locator("#setup-ssh-password").fill("synthetic-test-placeholder");
      }
    }
    if (operation === "import") await page.locator("#setup-tls-ca-file").setInputFiles({name: "synthetic.pem", mimeType: "text/plain", buffer: Buffer.from("Synthetic transport-only certificate fixture")});
    if (["custom profile", "profile removal refresh"].includes(operation)) await page.locator("#setup-profile").selectOption("synthetic-profile");
    await page.locator("#setup-system-label").fill("Submitted A");
    const r = await save(page, p);
    let field, expected;
    if (operation === "key refresh") {
      p.state.ssh_keys = [{ name: "synthetic-new", runtime_private_path: "/synthetic/new-key" }];
      await page.locator("#setup-refresh-keys-button").click();
      // The selected key disappeared. Do not silently install its replacement.
      field = page.locator("#setup-ssh-key-path"); expected = "";
    } else if (operation === "profile removal refresh") {
      p.state.profiles = [];
      await page.locator("#refresh-state-button").click();
      field = page.locator("#setup-profile"); expected = "";
    } else {
      const count = p.edits.length;
      const buttons = { trust: "setup-trust-remote-tls-button", import: "setup-tls-import-ca-button", "HA discovery": "setup-discover-ha-nodes-button", "key generation": "setup-generate-key-button", bootstrap: "setup-bootstrap-button" };
      if (operation === "custom profile") {
        await page.locator('[data-admin-view-button="builder"]').click();
        await page.locator("#profile-builder-load-button").click();
        await page.locator("#profile-builder-id").fill("synthetic-custom");
        await page.locator("#profile-builder-label").fill("Synthetic custom");
        await page.locator("#profile-builder-save-button").click();
      } else if (operation === "key generation") {
        // Save is refused while "Create a new key" is selected, and picking it
        // after the save is an edit of its own. Press its button without that.
        await page.locator("#setup-generate-key-button").dispatchEvent("click");
      } else await page.locator(`#${buttons[operation]}`).click();
      await expect.poll(() => p.edits.length).toBe(count + 1);
      const edit = p.edits[count];
      if (["trust", "import"].includes(operation)) {
        await edit.respond({bundle_path: "/synthetic/ca.pem", certificate_count: 1});
        field = page.locator("#setup-tls-ca-bundle-path"); expected = "/synthetic/ca.pem";
      } else if (operation === "HA discovery") {
        await edit.respond({ok: true, nodes: [{system_id: "node-c", label: "Synthetic C", host: "node-c.example.test"}], host_discovery: {attempted: false, ok: false}});
        field = page.locator('[data-ha-node-system-id="0"]'); expected = "node-c";
      } else if (operation === "key generation") {
        const key = {name: edit.body.name, runtime_private_path: "/synthetic/new-key"};
        p.state.ssh_keys = [key];
        await edit.respond({ok: true, key, keys: [key]});
        field = page.locator("#setup-ssh-key-path"); expected = "/synthetic/new-key";
      } else if (operation === "bootstrap") {
        await edit.respond({ok: true, host: edit.body.host, platform: edit.body.platform,
          service_user: edit.body.service_user, sudo_rules_installed: edit.body.install_sudo_rules,
          write_rules_installed: Boolean(edit.body.install_sudo_rules && edit.body.allow_write_commands),
          key_source: "synthetic", detail: "Synthetic bootstrap completed.", authorized_keys_path: null});
        // Successful bootstrap clears the submitted SSH fixture value without a new input event.
        field = page.locator("#setup-ssh-password"); expected = "";
      } else {
        const profile = {...p.state.profiles[0], id: "synthetic-custom", label: "Synthetic custom"};
        p.state.profiles.push(profile);
        await edit.respond({ok: true, profile, profiles: p.state.profiles});
        await expect(page.locator("#profile-builder-save-button")).toBeEnabled();
        await page.locator('[data-admin-view-button="operations"]').click();
        field = page.locator("#setup-profile"); expected = "synthetic-custom";
      }
    }
    await expect(field).toHaveValue(expected);
    await acknowledge(r); await finished(page);
    await expect(field).toHaveValue(expected);
    clean(p); await expectDiscard(page);
  });
}

for (const kind of ["catalog", "TLS suggestions"]) {
  test(`${kind} programmatic roundtrip cannot be acknowledged by the first save`, async ({page}) => {
    const p = await openFixture(page);
    if (kind === "catalog") {
      await page.locator("#setup-profile").selectOption("synthetic-profile");
    } else {
      await page.locator("#setup-inspect-tls-button").click();
      // A late inspection for a changed certificate name is dropped (#737),
      // so let this one land before the name is typed.
      await expect(page.locator('[data-tls-server-name="tls.example.test"]')).toBeVisible();
      await page.locator("#setup-tls-server-name").fill("tls.example.test");
    }
    const r = await save(page, p);
    if (kind === "catalog") {
      await page.locator('[data-admin-view-button="builder"]').click();
      for (const id of ["synthetic-second", "synthetic-profile"]) await page.locator(`#profile-catalog [data-profile-id="${id}"]`).click();
      await page.locator('[data-admin-view-button="operations"]').click();
      await expect(page.locator("#setup-profile")).toHaveValue(r.body.default_profile_id);
    } else {
      for (const name of ["second.example.test", "tls.example.test"]) await page.locator(`[data-tls-server-name="${name}"]`).click();
      await expect(page.locator("#setup-tls-server-name")).toHaveValue(r.body.tls_server_name);
    }
    await acknowledge(r); await finished(page); clean(p); await expectDiscard(page);
  });
}

for (const operation of ["TLS trust", "HA discovery", "key refresh", "custom profile"]) {
  test(`${operation} unchanged programmatic result leaves the pending acknowledgement valid`, async ({page}) => {
    const p = await openFixture(page);
    if (operation === "TLS trust") {
      await page.locator("#setup-tls-ca-bundle-path").fill("/synthetic/ca.pem");
      await page.locator("#setup-verify-ssl").check();
    } else if (operation === "key refresh") {
      p.state.ssh_keys = [{name: "synthetic-key", runtime_private_path: "/synthetic/key"}];
      await page.locator("#setup-ssh-enabled").check();
      await page.locator("#setup-ssh-key-mode").selectOption("reuse");
      await page.locator("#setup-refresh-keys-button").click();
      await page.locator("#setup-ssh-existing-key").selectOption("synthetic-key");
      await expect(page.locator("#setup-ssh-key-path")).toHaveValue("/synthetic/key");
    } else if (operation === "custom profile") {
      await page.locator("#setup-profile").selectOption("synthetic-profile");
    }
    const r = await save(page, p);
    if (operation === "key refresh") {
      const response = page.waitForResponse(response => response.url().endsWith("/api/admin/ssh-keys"));
      await page.locator("#setup-refresh-keys-button").click();
      await response;
      await expect(page.locator("#admin-status-banner")).toContainText("SSH key list refreshed");
    } else {
      if (operation === "custom profile") {
        await page.locator('[data-admin-view-button="builder"]').click();
        await page.locator("#profile-builder-load-button").click();
        await page.locator("#profile-builder-id").fill("synthetic-profile");
        await page.locator("#profile-builder-label").fill("Synthetic profile");
        await page.locator("#profile-builder-save-button").click();
      } else await page.locator(operation === "TLS trust" ? "#setup-trust-remote-tls-button" : "#setup-discover-ha-nodes-button").click();
      await expect.poll(() => p.edits.length).toBe(1);
      const result = operation === "TLS trust" ? {bundle_path: "/synthetic/ca.pem", certificate_count: 1}
        : operation === "HA discovery" ? {nodes: r.body.ha_nodes}
        : {ok: true, profile: p.state.profiles[0], profiles: p.state.profiles};
      await p.edits[0].respond(result);
      const button = operation === "TLS trust" ? "#setup-trust-remote-tls-button"
        : operation === "HA discovery" ? "#setup-discover-ha-nodes-button" : "#profile-builder-save-button";
      await expect(page.locator(button)).toBeEnabled();
      if (operation === "custom profile") await page.locator('[data-admin-view-button="operations"]').click();
    }
    await acknowledge(r); await finished(page); clean(p); await expectCleanReset(page);
  });
}

require("./fixture-suites/admin-owner-mixups")({ test, expect, root, renderFixture });
