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
test("platform keys save the UI path but setup uses only the Admin public mount", () => {
  const elements = { setupSshExistingKey: {}, setupSshKeyMode: { value: "reuse" }, setupSshEnabled: {checked:true},
    setupSshKeyPath: {}, setupSshKeyHelp: {} };
  const state = { sshKeys: [{name: "reader", runtime_private_path: "/run/ssh/reader"},
    {name: "reader", source: "external", fingerprint: "SHA256:fixture", admin_key_path: "/public/reader",
      runtime_private_path: "/runtime/reader"}] };
  const ctx = vm.createContext({ state, elements, escapeHtml: String });
  vm.runInContext(["sshKeyOption", "renderSshKeyOptions", "getSshKeyByName", "normalizeKeyMode", "applySelectedKey", "syncKeyHelp",
    "resolveBootstrapServiceKey"].map(fn).join("\n"), ctx);
  ctx.renderSshKeyOptions("external:reader");
  ctx.applySelectedKey();
  ctx.syncKeyHelp();
  assert.equal(elements.setupSshKeyPath.value, "/runtime/reader");
  assert.match(elements.setupSshKeyHelp.textContent, /SHA256:fixture/);
  assert.equal(ctx.resolveBootstrapServiceKey().service_key_path, "/public/reader");
  state.sshKeys.pop();
  ctx.renderSshKeyOptions(elements.setupSshExistingKey.value);
  ctx.applySelectedKey();
  assert.equal(elements.setupSshKeyPath.value, "");
  assert.throws(() => ctx.resolveBootstrapServiceKey());
});
