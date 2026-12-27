"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = require("./helpers/main_page_source").mainPageSource();
const TEMPLATE = fs.readFileSync(path.join(ROOT, "app/templates/index.html"), "utf8");
const STYLES = fs.readFileSync(path.join(ROOT, "app/static/style.css"), "utf8");

function functionSource(source, name) {
  const patterns = [`async function ${name}(`, `function ${name}(`];
  const start = patterns.reduce((found, pattern) => {
    const index = source.indexOf(pattern);
    return found === -1 || (index !== -1 && index < found) ? index : found;
  }, -1);
  assert.notEqual(start, -1, `function ${name} must exist`);
  const parametersEnd = source.indexOf(")", start);
  const bodyStart = source.indexOf("{", parametersEnd);
  let depth = 0;
  let quote = null;
  let lineComment = false;
  let blockComment = false;
  for (let index = bodyStart; index < source.length; index += 1) {
    const character = source[index];
    const next = source[index + 1];
    if (lineComment) {
      lineComment = character !== "\n";
      continue;
    }
    if (blockComment) {
      if (character === "*" && next === "/") {
        blockComment = false;
        index += 1;
      }
      continue;
    }
    if (quote) {
      if (character === "\\") index += 1;
      else if (character === quote) quote = null;
      continue;
    }
    if (character === "/" && next === "/") {
      lineComment = true;
      index += 1;
      continue;
    }
    if (character === "/" && next === "*") {
      blockComment = true;
      index += 1;
      continue;
    }
    if (character === "'" || character === '"' || character === "`") {
      quote = character;
      continue;
    }
    if (character === "{") depth += 1;
    else if (character === "}") {
      depth -= 1;
      if (depth === 0) return source.slice(start, index + 1);
    }
  }
  assert.fail(`function ${name} must have a complete body`);
}

const FUNCTION_NAMES = [
  "diskInventorySyncPlatformSupported",
  "diskInventorySyncModeSpec",
  "diskInventorySyncModeAvailability",
  "bootstrapWriteReason",
  "ledBootstrapWriteReason",
  "renderDiskInventorySyncControls",
  "diskInventorySyncConfirmText",
  "handleDiskInventorySyncClick",
];

function loadNamedFunctions(names, context) {
  const sandbox = vm.createContext(context);
  const source = names.map((name) => functionSource(APP_SOURCE, name)).join("\n");
  const exports = names.map((name) => `this.__${name} = ${name};`).join("\n");
  vm.runInContext(`${source}\n${exports}`, sandbox, { filename: "disk-inventory-sync.behavior.js" });
  return Object.fromEntries(names.map((name) => [name, sandbox[`__${name}`]]));
}

function loadFunctions(context) {
  return loadNamedFunctions(FUNCTION_NAMES, context);
}

function classList(initial = []) {
  const values = new Set(initial);
  return {
    values,
    add(name) { values.add(name); },
    remove(name) { values.delete(name); },
    toggle(name, force) {
      if (force === undefined ? !values.has(name) : force) values.add(name);
      else values.delete(name);
    },
    contains(name) { return values.has(name); },
  };
}

function button(mode) {
  return { dataset: { diskInventorySyncMode: mode }, classList: classList([]), disabled: false, title: "", textContent: "" };
}

function harness({
  platform = "core",
  sshEnabled = true,
  snapshotMode = false,
  authMode = "basic",
  confirmAnswer = true,
  writePolicyAllowed,
  writePolicyBlockReason = "Writes are disabled by policy.",
} = {}) {
  const statuses = [];
  const runs = [];
  const confirms = [];
  const state = {
    snapshotMode,
    selectedSystemId: "system-a",
    snapshot: { selected_system_id: "system-a", capabilities: { write_rules_installed: { status: "available" } }, sources: { ssh: { enabled: sshEnabled, ok: true } } },
    diskInventorySync: { inFlight: false },
  };
  const buttons = { multipath: button("multipath"), full: button("full") };
  const controls = { classList: classList(["hidden"]) };
  const context = {
    document: { getElementById: () => null },
    bootstrap: { readUiMutationAuthMode: authMode },
    state,
    currentPlatform: () => platform,
    diskInventorySyncControls: controls,
    diskInventorySyncButtons: [buttons.multipath, buttons.full],
    setStatus: (message, tone = "info") => statuses.push({ message, tone }),
    runDiskInventorySync: (mode, systemId) => { runs.push({ mode, systemId }); return Promise.resolve(); },
    confirmActionDialog: async (_title, message) => { confirms.push(message); return confirmAnswer; },
  };
  if (writePolicyAllowed !== undefined) {
    context.writePolicyAllowsWrites = () => writePolicyAllowed;
    context.writePolicyReason = () => writePolicyBlockReason;
  }
  const fns = loadFunctions(context);
  return { fns, state, buttons, controls, statuses, runs, confirms };
}

test("controls stay hidden in snapshot mode and on platforms without the TrueNAS middleware", () => {
  const snapshot = harness({ snapshotMode: true });
  snapshot.fns.renderDiskInventorySyncControls();
  assert.equal(snapshot.controls.classList.contains("hidden"), true);

  const linux = harness({ platform: "linux" });
  linux.fns.renderDiskInventorySyncControls();
  assert.equal(linux.controls.classList.contains("hidden"), true);

  const core = harness({ platform: "core" });
  core.fns.renderDiskInventorySyncControls();
  assert.equal(core.controls.classList.contains("hidden"), false);
  assert.equal(core.buttons.multipath.classList.contains("hidden"), false);
  assert.equal(core.buttons.full.classList.contains("hidden"), false);
  assert.equal(core.buttons.multipath.textContent, "Sync multipath table");
  assert.equal(core.buttons.full.textContent, "Full disk sync");

  const scale = harness({ platform: "scale" });
  scale.fns.renderDiskInventorySyncControls();
  assert.equal(scale.controls.classList.contains("hidden"), false);
  assert.equal(scale.buttons.multipath.classList.contains("hidden"), true, "multipath is CORE only");
  assert.equal(scale.buttons.full.disabled, false);
});

test("disk writes require installed grants for the selected system", async () => {
  const h = harness();
  h.state.snapshot.selected_system_id = h.state.selectedSystemId;
  for (const [capability, enabled] of [[undefined, false], [{ status: "unavailable", summary: "Read-only. Rerun bootstrap." }, false], [{ status: "available" }, true]]) {
    h.state.snapshot.capabilities = { write_rules_installed: capability };
    h.fns.renderDiskInventorySyncControls();
    assert.equal(h.buttons.full.disabled, !enabled);
    assert.equal(h.buttons.multipath.disabled, !enabled);
    if (!enabled) {
      assert.match(h.buttons.full.title, /bootstrap/i);
      await h.fns.handleDiskInventorySyncClick("full");
      assert.deepEqual(h.confirms, []);
      assert.deepEqual(h.runs, []);
    }
  }
  h.state.selectedSystemId = "other";
  h.fns.renderDiskInventorySyncControls();
  assert.equal(h.buttons.full.disabled, true, "a prior system cannot lend its proof");
});

test("a snapshot click never asks or runs anything", async () => {
  const h = harness({ snapshotMode: true });
  await h.fns.handleDiskInventorySyncClick("full");
  assert.deepEqual(h.confirms, []);
  assert.deepEqual(h.runs, []);
  assert.equal(h.statuses.at(-1).tone, "error");
});

test("a click asks a plain question and runs exactly once when the user agrees", async () => {
  const h = harness({ platform: "core" });
  h.fns.renderDiskInventorySyncControls();

  await h.fns.handleDiskInventorySyncClick("multipath");
  assert.deepEqual(h.confirms, [
    "Ask TrueNAS to rebuild its multipath table? Pools and data are not touched. This takes about a minute.",
  ]);
  assert.deepEqual(h.runs, [{ mode: "multipath", systemId: "system-a" }]);
  assert.equal(h.buttons.multipath.textContent, "Sync multipath table");

  await h.fns.handleDiskInventorySyncClick("full");
  assert.equal(h.confirms.at(-1), "Ask TrueNAS to re-scan its disks? Pools and data are not touched. This takes about a minute.");
  assert.deepEqual(h.runs.at(-1), { mode: "full", systemId: "system-a" });
});

test("declining the question runs nothing and leaves the buttons as they were", async () => {
  const h = harness({ platform: "core", confirmAnswer: false });
  h.fns.renderDiskInventorySyncControls();
  await h.fns.handleDiskInventorySyncClick("full");
  assert.equal(h.confirms.length, 1);
  assert.deepEqual(h.runs, []);
  assert.equal(h.buttons.full.textContent, "Full disk sync");
  assert.equal(h.buttons.full.disabled, false);
});

test("the run targets the system that was selected when the question was answered", async () => {
  const h = harness({ platform: "core" });
  h.state.selectedSystemId = "system-b";
  h.state.snapshot.selected_system_id = "system-b";
  await h.fns.handleDiskInventorySyncClick("full");
  assert.deepEqual(h.runs, [{ mode: "full", systemId: "system-b" }]);
});

test("buttons are disabled with a title reason for SSH off, in-flight sync, and unsupported mode", async () => {
  const sshOff = harness({ platform: "core", sshEnabled: false });
  sshOff.fns.renderDiskInventorySyncControls();
  assert.equal(sshOff.buttons.full.disabled, true);
  assert.match(sshOff.buttons.full.title, /SSH is off for this system/);
  await sshOff.fns.handleDiskInventorySyncClick("full");
  assert.deepEqual(sshOff.confirms, []);
  assert.deepEqual(sshOff.runs, []);
  assert.match(sshOff.statuses.at(-1).message, /SSH is off/);

  const busy = harness({ platform: "core" });
  busy.state.diskInventorySync.inFlight = true;
  busy.fns.renderDiskInventorySyncControls();
  assert.equal(busy.buttons.multipath.disabled, true);
  assert.match(busy.buttons.multipath.title, /already running/);

  const scale = harness({ platform: "scale" });
  const availability = scale.fns.diskInventorySyncModeAvailability("multipath");
  assert.equal(availability.available, false);
  assert.match(availability.reason, /only available on TrueNAS CORE/);
  scale.fns.renderDiskInventorySyncControls();
  assert.equal(scale.buttons.full.disabled, false);
  assert.match(scale.buttons.full.title, /re-scan all of its disks/);
});

test("optional write-policy hooks disable the controls and click handler with the exact reason", async () => {
  const reason = "Sign in to enable this write.";
  const blocked = harness({ platform: "core", writePolicyAllowed: false, writePolicyBlockReason: reason });

  blocked.fns.renderDiskInventorySyncControls();
  assert.equal(blocked.buttons.full.disabled, true);
  assert.equal(blocked.buttons.full.title, reason);

  const clickBlocked = harness({ platform: "core", writePolicyAllowed: false, writePolicyBlockReason: reason });
  await clickBlocked.fns.handleDiskInventorySyncClick("full");
  assert.deepEqual(clickBlocked.runs, []);
  assert.deepEqual(clickBlocked.confirms, []);
  assert.equal(clickBlocked.buttons.full.disabled, true);
  assert.equal(clickBlocked.buttons.full.title, reason);
  assert.deepEqual(clickBlocked.statuses.at(-1), { message: reason, tone: "error" });

  const prePolicyMerge = harness({ platform: "core" });
  prePolicyMerge.fns.renderDiskInventorySyncControls();
  assert.equal(prePolicyMerge.buttons.full.disabled, false);
});

test("network mode enables disk sync when the effective write policy allows writes", async () => {
  const h = harness({ platform: "core", authMode: "network", writePolicyAllowed: true });

  h.fns.renderDiskInventorySyncControls();

  assert.equal(h.buttons.multipath.disabled, false);
  assert.equal(h.buttons.full.disabled, false);

  await h.fns.handleDiskInventorySyncClick("full");
  assert.equal(h.confirms.length, 1);
  assert.deepEqual(h.runs, [{ mode: "full", systemId: "system-a" }]);
});

function diskInventorySyncRunHarness(selectedSystemId = "system-a") {
  const requests = [];
  const state = {
    selectedSystemId,
    snapshot: { selected_system_id: selectedSystemId },
    diskInventorySync: { inFlight: false },
  };
  const fns = loadNamedFunctions(
    ["diskInventorySyncModeSpec", "formatDiskInventorySyncResult", "renderDiskInventorySyncStatuses", "runDiskInventorySync"],
    {
      state,
      renderDiskInventorySyncControls() {},
      setStatus() {},
      refreshSnapshot() { throw new Error("a failed job must not refresh"); },
      encodeURIComponent,
      Date,
      fetchJson: async (url, options) => {
        requests.push({ url, options });
        state.selectedSystemId = "system-c";
        return { state: "FAILED", message: "Synthetic failure.", elapsed_seconds: 0 };
      },
      window: {
        setInterval() { return 1; },
        clearInterval() {},
      },
    },
  );
  return { fns, requests };
}

test("run keeps the confirmed system target immutable", async () => {
  const { fns, requests } = diskInventorySyncRunHarness("system-b");

  await fns.runDiskInventorySync("full", "system-a");

  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, "/api/systems/system-a/disk-inventory-sync");
});

test("run passes the in-page Basic-auth option to fetchJson", async () => {
  const { fns, requests } = diskInventorySyncRunHarness();

  await fns.runDiskInventorySync("full", "system-a");

  assert.equal(requests.length, 1);
  assert.equal(requests[0].options.method, "POST");
  assert.equal(requests[0].options.readUiAuth, true);
  assert.deepEqual(JSON.parse(requests[0].options.body), { mode: "full", confirm: true });
});

test("template places the action group in the enclosure header beside the view toggles", () => {
  const actionsStart = TEMPLATE.indexOf('<div class="panel-header-actions">');
  const groupStart = TEMPLATE.indexOf('id="disk-inventory-sync-controls"');
  const connectionsToggle = TEMPLATE.indexOf('id="sas-fabric-toggle-button"');
  const heatmapControls = TEMPLATE.indexOf('id="heatmap-controls"');
  const legend = TEMPLATE.indexOf('<div class="legend">');
  assert.notEqual(actionsStart, -1);
  assert.ok(groupStart > actionsStart, "group must be inside the header actions");
  assert.ok(groupStart > connectionsToggle, "group sits right of the Connections toggle");
  assert.ok(groupStart < heatmapControls, "group precedes the heat map controls");
  assert.ok(groupStart < legend, "group precedes the legend");
  assert.ok(TEMPLATE.indexOf('id="detail-led-controls"') > legend, "group is not in the Slot Details panel");
  assert.match(TEMPLATE, /id="disk-inventory-sync-controls"[^>]*class="disk-inventory-sync-controls hidden"/);
  assert.match(TEMPLATE, /role="group" aria-label="TrueNAS disk inventory"/);
  assert.match(TEMPLATE, /data-disk-inventory-sync-mode="multipath"[^>]*>\s*Sync multipath table/);
  assert.match(TEMPLATE, /data-disk-inventory-sync-mode="full"[^>]*>\s*Full disk sync/);
  assert.doesNotMatch(TEMPLATE, /disk-inventory-sync-hint/, "the timed confirm hint is gone");
  assert.match(STYLES, /\.disk-inventory-sync-controls\s*\{[^}]*flex-wrap:\s*wrap/);
  assert.doesNotMatch(STYLES, /data-armed/);
});

test("app wires the buttons through a confirm dialog to the guarded route", () => {
  assert.match(APP_SOURCE, /querySelectorAll\("\[data-disk-inventory-sync-mode\]"\)/);
  assert.match(APP_SOURCE, /handleDiskInventorySyncClick\(button\.dataset\.diskInventorySyncMode\)/);
  assert.match(functionSource(APP_SOURCE, "handleDiskInventorySyncClick"), /confirmActionDialog\([\s\S]*diskInventorySyncConfirmText\(mode\)/);
  assert.doesNotMatch(APP_SOURCE, /armDiskInventorySync|armedMode|Confirm sync/);
  assert.match(APP_SOURCE, /\/api\/systems\/\$\{encodeURIComponent\(systemId\)\}\/disk-inventory-sync/);
  assert.match(APP_SOURCE, /JSON\.stringify\(\{ mode, confirm: true \}\)/);
  const renderAll = functionSource(APP_SOURCE, "renderAll");
  assert.match(renderAll, /renderDiskInventorySyncControls\(\)/);
});

test("main UI confirmActionDialog focuses Cancel, cancels on Escape, returns focus, and exposes ARIA labels (#2016)", async () => {
  let focused = null;
  const trigger = { isConnected: true, focus() { focused = "trigger"; } };
  const listeners = { dialog: {}, confirm: {}, cancel: {} };
  const bind = (bag) => ({
    textContent: "",
    addEventListener(t, fn) { (bag[t] ||= []).push(fn); },
    removeEventListener(t, fn) { bag[t] = (bag[t] || []).filter((f) => f !== fn); },
    focus() { focused = bag === listeners.cancel ? "cancel" : "confirm"; },
  });
  const confirmBtn = bind(listeners.confirm);
  const cancelBtn = bind(listeners.cancel);
  const dialog = {
    open: false,
    addEventListener(t, fn) { (listeners.dialog[t] ||= []).push(fn); },
    removeEventListener(t, fn) { listeners.dialog[t] = (listeners.dialog[t] || []).filter((f) => f !== fn); },
    showModal() {
      this.open = true;
      setImmediate(() => {
        assert.equal(focused, "cancel", "Cancel must receive initial focus");
        for (const fn of [...(listeners.dialog.cancel || [])]) fn({ preventDefault() {} });
      });
    },
    close() { this.open = false; },
    removeAttribute() { this.open = false; },
  };
  const fns = loadNamedFunctions(["confirmActionDialog"], {
    window: {},  // Not inside another page.
    document: { activeElement: trigger },
    confirmActionDialogEl: dialog,
    confirmActionTitle: { textContent: "" },
    confirmActionMessage: { textContent: "" },
    confirmActionConfirm: confirmBtn,
    confirmActionCancel: cancelBtn,
  });
  assert.equal(await fns.confirmActionDialog("Run sync?", "Body", "Run sync", trigger), false);
  assert.equal(dialog.open, false);
  assert.equal(focused, "trigger", "Escape returns focus to the trigger button");
  assert.match(TEMPLATE, /id="confirm-action-dialog"[^>]*aria-modal="true"[^>]*aria-labelledby="confirm-action-title"[^>]*aria-describedby="confirm-action-message"/);
  assert.match(TEMPLATE, /class="button danger"[^>]*id="confirm-action-confirm"[\s\S]*class="button secondary"[^>]*id="confirm-action-cancel"/);
});
