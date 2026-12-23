"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../../admin_service/static/admin.js"), "utf8");
const fn = (name) => source.match(new RegExp(`  (?:async )?function ${name}\\([^]*?\\n  }`))[0];

test("the key-list refresh shows configured warnings even without a selectable key and clears corrected ones", async () => {
  const note = { textContent: "" };
  const state = {};
  const warning = "Private key <example> needs chmod 600.";
  let warnings = [warning];
  const context = vm.createContext({ state, elements: { setupSshKeyWarnings: note },
    fetchJson: async () => ({ keys: [], ssh_key_warnings: warnings }), setupDraftSnapshot() {},
    syncKeyMode() {}, recordSetupDraftChange() {}, setBanner() {} });
  vm.runInContext(`${fn("syncKeyHelp")}\n${fn("loadSshKeys")}`, context);
  await context.loadSshKeys();
  assert.equal(note.textContent, warning);
  warnings = [];
  await context.loadSshKeys();
  assert.equal(note.textContent, "");
});

test("edit, refresh, manual setup and New system preserve key ownership", async (t) => {
  const elements = { setupSshExistingKey: {}, setupSshKeyMode: {}, setupSshEnabled: { checked: true },
    setupSshKeyPath: {}, setupSshKeyHelp: {} };
  const managed = { name: "reader", runtime_private_path: "/run/ssh/reader" };
  const key = { name: "reader", source: "external", fingerprint: "SHA256:fixture", admin_key_path: "/public/reader",
    runtime_private_path: "/runtime/reader", public_key: "synthetic" };
  const state = { sshKeys: [managed, key] };
  const ctx = vm.createContext({ state, elements, escapeHtml: String });
  vm.runInContext(["sshKeyOption", "renderSshKeyOptions", "getSshKeyByName", "normalizeKeyMode", "applySelectedKey",
    "loadSetupSshKey", "defaultKeyMode", "offerKeyName", "isEditingLoadedSystem", "syncKeyMode", "syncKeyHelp", "resolveBootstrapServiceKey"].map(fn).join("\n"), ctx);
  const edit = (system) => { ctx.loadSetupSshKey(system); ctx.syncKeyMode(); };
  edit({ ssh_key_path: key.runtime_private_path });
  assert.equal(elements.setupSshKeyPath.value, key.runtime_private_path);
  assert.match(elements.setupSshKeyHelp.textContent, /SHA256:fixture/);
  for (const mode of ["reuse", "manual"]) {
    elements.setupSshKeyMode.value = mode;
    const payload = ctx.resolveBootstrapServiceKey();
    assert.equal(payload.service_key_source, "external");
    assert.equal(payload.service_key_name, key.name);
    assert.equal(payload.service_key_path, key.admin_key_path);
    assert.equal(payload.service_public_key, key.public_key);
  }
  edit({ ssh_key_path: key.runtime_private_path });
  edit(null);
  assert.equal(elements.setupSshKeyPath.value, "");
  assert.throws(() => ctx.resolveBootstrapServiceKey());
  edit({ ssh_key_path: key.runtime_private_path });
  state.sshKeys.pop();
  ctx.syncKeyMode();
  assert.equal(elements.setupSshKeyMode.value, "reuse");
  assert.equal(elements.setupSshKeyPath.value, "");
  assert.throws(() => ctx.resolveBootstrapServiceKey());
  edit({ ssh_key_path: "/run/ssh/id_truenas", ssh_key_path_explicit: false });
  assert.equal(elements.setupSshKeyPath.value, "");
  assert.throws(() => ctx.resolveBootstrapServiceKey());
  edit({ ssh_key_id: "reader", ssh_key_path: managed.runtime_private_path });
  assert.match(elements.setupSshKeyHelp.textContent, /reader/);
  assert.throws(() => ctx.resolveBootstrapServiceKey());
  state.sshKeys.push(key);
  edit({ ssh_key_id: "reader", ssh_key_path: managed.runtime_private_path });
  assert.equal(ctx.resolveBootstrapServiceKey().service_key_source, "external");
  state.sshKeys.pop();
  edit({ ssh_key_path: managed.runtime_private_path });
  elements.setupSshExistingKey.value = "";
  ctx.syncKeyMode();
  assert.equal(elements.setupSshKeyPath.value, "");
  await t.test("Start Fresh preselects a managed key after the Compose picker has been drawn", () => {
    edit(null);
    assert.equal(elements.setupSshExistingKey.value, managed.name);
    assert.equal(elements.setupSshKeyPath.value, managed.runtime_private_path);
  });
});
