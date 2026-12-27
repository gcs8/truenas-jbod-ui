"use strict";
// The form for the first BMC bay number: advice is never a choice, and a choice belongs to one host and layout.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const SOURCE = fs.readFileSync(path.join(__dirname, "../../admin_service/static/admin_bmc_bays.js"), "utf8");

function form({ editing = false, saved = null, needs = true, reply = async () => ({ advice: "Only 1 fits." }) } = {}) {
  const nodes = {};
  const node = (id) => nodes[id] ||= {
    hidden: false, disabled: false, value: "", textContent: "", classes: {},
    get valueAsNumber() { return Number(this.value); },
    classList: { toggle(name, on) { nodes[id].classes[name] = on; } },
    addEventListener(_type, handler) { this.click = handler; },
  };
  const window = {};
  vm.runInNewContext(SOURCE, { window, document: { getElementById: node } });
  const elements = { setupPlatform: { value: "ipmi" }, setupSystemId: { value: "new-id" }, setupBmcHost: { value: "bmc.example.test" }, setupBmcHelp: {} };
  const state = { loadedSystemId: editing ? "old-id" : null, setupEditorGeneration: 1, sessionStopped: false };
  const profile = { id: "front-12", needs_bmc_number: needs };
  const posts = [];
  let owned = true;
  const api = window.setupBmcBays({
    elements, state, isEditingLoadedSystem: () => editing, getSystemById: () => ({ first_bmc_bay_number: saved }), currentPinnedProfile: () => profile,
    collectSetupPayload: () => ({ label: "Server", platform: "ipmi", default_profile_id: profile.id, bmc_host: elements.setupBmcHost.value, bmc_username: "reader", bmc_password: "x" }),
    captureAdminEditorOperation: () => ({ owns: () => owned }),
    fetchJson: async (url, options) => { posts.push([url, options]); return reply(); },
  });
  api.sync(true, true);
  return { api, elements, state, posts, disown() { owned = false; }, field: node("setup-first-bmc-bay"), check: node("setup-check-bmc-bays"),
    group: node("setup-bmc-numbering"), advice: node("setup-bmc-advice"), note: node("setup-bmc-check-note") };
}

test("the check gives advice and leaves the number to the person", async () => {
  const page = form();
  assert.equal(page.field.disabled, false);
  assert.deepEqual({ ...page.api.choice() }, {});
  await page.check.click();
  assert.equal(page.advice.textContent, "Only 1 fits.");
  assert.equal(page.field.value, "");
  assert.equal(page.posts[0][1].readOnly, true);
  page.field.value = "0";
  assert.deepEqual({ ...page.api.choice() }, { first_bmc_bay_number: 0 }, "0 is a choice, not a missing value");
});

test("another host or platform needs a new confirmation", () => {
  const page = form();
  page.field.value = "1";
  page.api.sync();
  assert.equal(page.field.value, "1", "an unrelated refresh keeps it");
  page.elements.setupBmcHost.value = "other.example.test";
  page.api.sync();
  assert.equal(page.field.value, "");
  page.elements.setupPlatform.value = "linux";
  page.api.sync();
  assert.equal(page.group.hidden, true);
  assert.equal(page.field.disabled, true, "a hidden required field must not block Save");
});

test("an existing system shows the way to a new ID and sends nothing", async () => {
  const page = form({ editing: true });
  assert.equal(page.field.disabled, true);
  assert.equal(page.check.classes.hidden, true);
  assert.match(page.note.textContent, /new system with a new ID/);
  await page.check.click();
  assert.equal(page.posts.length, 0);
  assert.deepEqual({ ...page.api.choice() }, {});
  assert.match(form({ editing: true, saved: 1 }).note.textContent, /locate light on one known bay/);
  assert.equal(form({ needs: false }).group.hidden, true);
});

test("a failed check says why, and an edit during a slow check frees the button", async () => {
  const failed = form({ reply: async () => { throw new Error("BMC sign-in failed. Check the username and password."); } });
  await failed.check.click();
  assert.match(failed.advice.textContent, /sign-in failed/);
  assert.equal(failed.check.disabled, false);

  let answer;
  const slow = form({ reply: () => new Promise((resolve) => { answer = resolve; }) });
  const running = slow.check.click();
  assert.equal(slow.check.disabled, true);
  slow.disown();
  slow.api.retire();
  assert.equal(slow.check.disabled, false);
  answer({ advice: "Only 0 fits." });
  await running;
  assert.doesNotMatch(slow.advice.textContent, /Only 0 fits/, "a late answer belongs to the old form");
});
