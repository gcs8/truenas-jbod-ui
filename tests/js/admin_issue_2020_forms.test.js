"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const ADMIN_SOURCE = [
  "admin_service/static/admin_profile_model.js",
  "admin_service/static/admin.js",
].map((file) => fs.readFileSync(path.join(ROOT, file), "utf8")).join("\n");
const ADMIN_TEMPLATE = fs.readFileSync(path.join(ROOT, "admin_service/templates/index.html"), "utf8");
const FIXTURE_SCRIPT = fs.readFileSync(path.join(ROOT, "scripts/build_ui_crawl_fixture.py"), "utf8");

function functionSource(source, name) {
  const patterns = [`async function ${name}(`, `function ${name}(`];
  const start = patterns.reduce((found, pattern) => {
    const index = source.indexOf(pattern);
    return found === -1 || (index !== -1 && index < found) ? index : found;
  }, -1);
  assert.notEqual(start, -1, `function ${name} must exist`);
  let parametersEnd = source.indexOf("(", start);
  let parenDepth = 0;
  for (; parametersEnd < source.length; parametersEnd += 1) {
    if (source[parametersEnd] === "(") parenDepth += 1;
    else if (source[parametersEnd] === ")") {
      parenDepth -= 1;
      if (parenDepth === 0) break;
    }
  }
  const bodyStart = source.indexOf("{", parametersEnd);
  let depth = 0;
  let quote = null;
  let lineComment = false;
  let blockComment = false;
  for (let index = bodyStart; index < source.length; index += 1) {
    const ch = source[index];
    const next = source[index + 1];
    if (lineComment) {
      lineComment = ch !== "\n";
      continue;
    }
    if (blockComment) {
      if (ch === "*" && next === "/") {
        blockComment = false;
        index += 1;
      }
      continue;
    }
    if (quote) {
      if (ch === "\\") index += 1;
      else if (ch === quote) quote = null;
      continue;
    }
    if (ch === "/" && next === "/") {
      lineComment = true;
      index += 1;
      continue;
    }
    if (ch === "/" && next === "*") {
      blockComment = true;
      index += 1;
      continue;
    }
    if (ch === "'" || ch === '"' || ch === "`") {
      quote = ch;
      continue;
    }
    if (ch === "{") depth += 1;
    else if (ch === "}") {
      depth -= 1;
      if (depth === 0) return source.slice(start, index + 1);
    }
  }
  assert.fail(`function ${name} must have a complete body`);
}

function classList() {
  const set = new Set();
  return {
    add: (...names) => names.forEach((n) => set.add(n)),
    remove: (...names) => names.forEach((n) => set.delete(n)),
    toggle: (name, force) => (force === undefined ? (set.has(name) ? set.delete(name) : set.add(name)) : (force ? set.add(name) : set.delete(name))),
    contains: (name) => set.has(name),
  };
}

function loadAdmin(names, bindings = {}) {
  const context = vm.createContext({
    Array,
    Boolean,
    Error,
    Map,
    Math,
    Number,
    Object,
    RegExp,
    Set,
    String,
    ...bindings,
  });
  vm.runInContext(
    `${names.map((name) => functionSource(ADMIN_SOURCE, name)).join("\n")}\nglobalThis.__api = { ${names.join(", ")} };`,
    context,
    { filename: "admin.js" }
  );
  return context.__api;
}

test("2020-1: SSH heading and existing-system summary mark SSH required on Linux and ESXi", () => {
  assert.match(ADMIN_TEMPLATE, /<h3 id="setup-ssh-heading">SSH \(optional\)<\/h3>/);
  const setupSshHeading = { textContent: "SSH (optional)" };
  const elements = {
    setupPlatform: { value: "linux" },
    setupSshHeading,
    setupSshSudoPasswordField: { classList: classList() },
    setupSshSudoPassword: { value: "" },
    setupBootstrapPanel: { classList: classList() },
    setupBootstrapCopy: { textContent: "" },
    setupSshCommandsNote: { innerHTML: "" },
    setupSshCommands: { value: "" },
    existingSystemSummary: { innerHTML: "" },
    currentSystemsList: { innerHTML: "" },
    currentDefaultSystem: { textContent: "" },
    existingSystemSelect: { innerHTML: "", value: "linux-box" },
    existingSystemDeleteButton: { disabled: false },
    existingSystemDeleteHistoryToggle: { disabled: false, checked: false },
    existingSystemDeleteHistoryLabel: { textContent: "" },
    existingSystemResetButton: { disabled: false },
    existingSystemHelp: { textContent: "" },
  };
  const state = {
    systems: [
      { id: "linux-box", label: "Linux Box", platform: "linux", ssh_enabled: false, storage_views: [] },
      { id: "esxi-box", label: "ESXi Box", platform: "esxi", ssh_enabled: false, storage_views: [] },
      { id: "core-box", label: "CORE Box", platform: "core", ssh_enabled: false, storage_views: [] },
    ],
    defaultSystemId: "linux-box",
    selectedExistingSystemId: "linux-box",
    loadedSystemId: null,
    sessionStopped: false,
  };
  const api = loadAdmin([
    "escapeHtml",
    "currentSetupPlatform",
    "platformSupportsBootstrap",
    "platformSupportsSavedSudo",
    "setupPlatformUsesSshOnlyHost",
    "sshStatusLabel",
    "syncPlatformSpecificSetupFields",
    "renderExistingSystemCatalog",
  ], {
    elements,
    state,
    unchangedRedactedSshCommands: () => false,
  });

  elements.setupPlatform.value = "linux";
  api.syncPlatformSpecificSetupFields();
  assert.equal(setupSshHeading.textContent, "SSH (required)");

  elements.setupPlatform.value = "esxi";
  api.syncPlatformSpecificSetupFields();
  assert.equal(setupSshHeading.textContent, "SSH (required)");

  elements.setupPlatform.value = "core";
  api.syncPlatformSpecificSetupFields();
  assert.equal(setupSshHeading.textContent, "SSH (optional)");

  api.renderExistingSystemCatalog();
  assert.match(elements.currentSystemsList.innerHTML, /Linux Box.*SSH required/);
  assert.match(elements.currentSystemsList.innerHTML, /ESXi Box.*SSH required/);
  assert.match(elements.currentSystemsList.innerHTML, /CORE Box.*SSH optional/);
});

test("2020-4: existing-system dropdown is labelled System to delete", () => {
  assert.match(
    ADMIN_TEMPLATE,
    /<span>System to delete<\/span>\s*<select id="existing-system-select"><\/select>/
  );
  assert.doesNotMatch(ADMIN_TEMPLATE, /<span>Selected system<\/span>/);
});

test("2020-5: Detect automatically renders no layout as if it were detected", () => {
  const elements = {
    setupProfile: { value: "" },
    profilePreviewBadge: { textContent: "" },
    profilePreviewSummary: { textContent: "" },
    profilePreviewGrid: { innerHTML: "stale", style: {}, dataset: {}, classList: classList() },
    profilePreviewMeta: { innerHTML: "stale" },
  };
  const state = {
    selectedProfileId: "",
    profiles: [
      { id: "first-layout", label: "First Layout", summary: "First Layout summary", rows: 2, columns: 2, slot_count: 4 },
    ],
  };
  let cleared = 0;
  const api = loadAdmin([
    "currentPinnedProfileId",
    "currentPinnedProfile",
    "renderProfilePreview",
  ], {
    elements,
    state,
    clearProfilePreviewGeometry: () => { cleared += 1; },
    buildProfileRows: () => [[0, 1], [2, 3]],
    applyProfilePreviewGeometry: () => {},
    buildProfilePreviewGeometry: () => ({}),
    renderProfilePreviewCells: () => '<div class="profile-preview-cell">0</div>',
    countSlots: () => 4,
    escapeHtml: (value) => String(value),
  });

  api.renderProfilePreview();
  assert.equal(elements.profilePreviewGrid.innerHTML, "");
  assert.equal(elements.profilePreviewMeta.innerHTML, "");
  assert.doesNotMatch(elements.profilePreviewSummary.textContent, /First Layout summary/);
  assert.notEqual(elements.profilePreviewBadge.textContent, "Auto Preview");
  assert.equal(cleared, 1);

  elements.setupProfile.value = "first-layout";
  api.renderProfilePreview();
  assert.equal(elements.profilePreviewSummary.textContent, "First Layout summary");
  assert.match(elements.profilePreviewGrid.innerHTML, /profile-preview-cell/);
});

test("2020-6: unknown binding mode falls back to auto instead of blanking Match drives by", () => {
  const options = ["auto", "pool", "serial", "hybrid"];
  const select = {
    options: options.map((value) => ({ value })),
    _value: "auto",
    get value() { return this._value; },
    set value(next) { this._value = options.includes(next) ? next : ""; },
  };
  const elements = {
    setupStorageViewEditor: { classList: classList(), querySelectorAll: () => [] },
    setupStorageViewEmpty: { classList: classList() },
    setupStorageViewTemplateBadge: { textContent: "" },
    setupStorageViewBindingMode: select,
    setupPlatform: { value: "core" },
  };
  const view = {
    id: "manual-view",
    label: "Manual View",
    kind: "manual",
    template_id: "synthetic-manual",
    binding: { mode: "manual" },
    render: {},
  };
  const state = {
    selectedStorageViewId: "manual-view",
    setupEditorGeneration: 1,
    profiles: [],
    storageViewTemplates: [{ id: "synthetic-manual", label: "Manual" }],
  };
  const api = loadAdmin([
    "currentSetupPlatform",
    "syncStorageViewEditorFromState",
  ], {
    elements,
    state,
    ensureStorageViewSelection: () => view,
    getStorageViewTemplate: () => state.storageViewTemplates[0],
    storageViewProfile: () => null,
    haTargetOptions: () => [],
    syncStorageViewFieldVisibility: () => {},
    storageViewFirstBay: () => 1,
    setNote: () => {},
    describeBaysOutsideView: () => "",
    orderedStorageViewSlotIndices: () => [],
    storageViewAddHelpText: () => "",
    liveEnclosureMatchesForProfile: () => [],
    renderStorageViewList: () => {},
    renderStorageViewCandidates: () => {},
    renderStorageViewPreview: () => {},
    storageViewEditorValues: () => new Map(),
  });

  api.syncStorageViewEditorFromState();
  assert.equal(select.value, "auto");
  assert.doesNotMatch(FIXTURE_SCRIPT, /"binding":\s*\{"mode":\s*"manual"/);
});

function fakeField(id, value = "") {
  const attrs = new Map();
  const listeners = new Map();
  let focused = false;
  const parent = {
    errorNode: null,
    querySelector: (sel) => (sel === ".field-error" ? parent.errorNode : null),
    appendChild: (node) => { parent.errorNode = node; return node; },
  };
  return {
    id,
    value,
    focused: () => focused,
    focus: () => { focused = true; },
    scrollIntoView: () => {},
    closest: () => parent,
    parentElement: parent,
    get errorEl() { return parent.errorNode; },
    setAttribute: (k, v) => attrs.set(k, String(v)),
    getAttribute: (k) => attrs.get(k) ?? null,
    removeAttribute: (k) => attrs.delete(k),
    addEventListener: (ev, fn) => listeners.set(ev, fn),
    trigger: (ev) => listeners.get(ev)?.(),
  };
}

test("2020-2: missing fields for Save and Restore keep top banner, set field error, and focus field", async () => {
  const banners = [];
  const label = fakeField("setup-system-label", "");
  const host = fakeField("setup-truenas-host", "");
  const sshHost = fakeField("setup-ssh-host", "");
  const sshEnabled = fakeField("setup-ssh-enabled", "");
  sshEnabled.checked = true;
  const pickBtn = fakeField("backup-import-pick-button");
  const elements = {
    setupSystemLabel: label,
    setupTruenasHost: host,
    setupSshHost: sshHost,
    setupSshEnabled: sshEnabled,
    setupBmcHost: fakeField("setup-bmc-host", ""),
    setupSshKeyMode: { value: "none" },
    setupResult: { textContent: "" },
    backupImportPickButton: pickBtn,
    backupImportResult: { textContent: "" },
  };
  const state = { setupEditorGeneration: 1, setupDraftRevision: 1, loadedSystemId: null, selectedExistingSystemId: "" };
  const api = loadAdmin([
    "setupPlatformUsesSshOnlyHost",
    "setupPlatformUsesBmcOnlyHost",
    "clearFieldError",
    "showFieldError",
    "missingSetupHostField",
    "createSystem",
    "runImportBackup",
  ], {
    elements,
    state,
    document: {
      createElement: () => ({ className: "", textContent: "", hidden: false, setAttribute() {} }),
      querySelectorAll: () => [],
    },
    setBanner: (msg, tone) => banners.push([msg, tone]),
    collectSetupPayload: () => ({
      label: label.value.trim(),
      truenas_host: host.value.trim() || sshHost.value.trim(),
      platform: elements.platform || "core",
      ssh_enabled: Boolean(sshEnabled.checked),
    }),
    normalizeKeyMode: () => "none",
    readSelectedImportFile: () => null,
    readOptionalSecretValue: () => null,
  });

  await api.createSystem();
  assert.equal(banners.at(-1)[1], "error");
  assert.equal(label.focused(), true);
  assert.equal(label.getAttribute("aria-invalid"), "true");
  assert.match(label.errorEl.textContent, /name/i);
  assert.match(elements.setupResult.textContent, /required/i);

  label.value = "My NAS";
  elements.platform = "linux";
  await api.createSystem();
  assert.equal(sshHost.focused(), true);
  assert.equal(sshHost.getAttribute("aria-invalid"), "true");

  await api.runImportBackup();
  assert.equal(banners.at(-1)[0], "Choose a backup file before importing.");
  assert.equal(pickBtn.focused(), true);
  assert.equal(pickBtn.getAttribute("aria-invalid"), "true");
  assert.equal(elements.backupImportResult.textContent, "Choose a backup file before importing.");
});

test("2020-3: Restore, History cleanup, and Move history are grouped in separate visual blocks", () => {
  const colStart = ADMIN_TEMPLATE.indexOf('<div class="backup-column">');
  const colEnd = ADMIN_TEMPLATE.indexOf('<section id="admin-section-systems"', colStart);
  const col = ADMIN_TEMPLATE.slice(colStart, colEnd);
  assert.equal((col.match(/class="backup-subgroup"/g) || []).length, 3);
  assert.match(col, /<h3>Restore<\/h3>/);
  assert.match(col, /<h3 id="admin-section-history">History cleanup<\/h3>/);
  assert.match(col, /<h3[^>]*>Move history<\/h3>/);
});

test("2020-9: beforeunload warns only for real unsaved edits and never after Save, Discard, restore, or Admin restart", () => {
  let runtimeDirty = false;
  const state = {
    setupDirty: false,
    profileBuilderDirty: false,
    unloadWarningSuppressed: false,
    sessionStopped: false,
  };
  const api = loadAdmin([
    "hasUnsavedAdminChanges",
    "handleBeforeUnload",
    "clearUnsavedAfterRestore",
  ], {
    state,
    hasUnsavedRuntimeBehaviorChanges: () => runtimeDirty,
  });

  const fire = () => {
    let prevented = false;
    const ev = { returnValue: undefined, preventDefault: () => { prevented = true; } };
    api.handleBeforeUnload(ev);
    return { prevented, returnValue: ev.returnValue };
  };

  assert.equal(fire().prevented, false, "clean page does not warn");
  state.setupDirty = true;
  assert.equal(fire().prevented, true, "dirty setup warns");
  assert.equal(fire().returnValue, "");

  state.setupDirty = false;
  assert.equal(fire().prevented, false, "saved/discarded setup does not warn");

  runtimeDirty = true;
  assert.equal(fire().prevented, true, "dirty timing settings warn");
  runtimeDirty = false;
  assert.equal(fire().prevented, false, "saved/discarded timing settings do not warn");

  state.setupDirty = true;
  api.clearUnsavedAfterRestore();
  assert.equal(fire().prevented, false, "restore suppresses unload warning");

  state.setupDirty = true;
  state.unloadWarningSuppressed = true;
  assert.equal(fire().prevented, false, "Admin-initiated restart suppresses unload warning");
});

test("2020-8: schedules show plain words only for certain daily, weekly, and monthly times", () => {
  const backupModel = require("../../admin_service/static/admin_backup_model.js");
  assert.equal(typeof backupModel.describeSchedule, "function");
  assert.equal(backupModel.describeSchedule("0 4 * * *"), "Every day at 04:00 (0 4 * * *)");
  assert.equal(backupModel.describeSchedule("30 2 * * 0"), "Every Sunday at 02:30 (30 2 * * 0)");
  assert.equal(backupModel.describeSchedule("30 2 * * 7"), "Every Sunday at 02:30 (30 2 * * 7)");
  assert.equal(backupModel.describeSchedule("15 14 * * 1"), "Every Monday at 14:15 (15 14 * * 1)");
  assert.equal(backupModel.describeSchedule("0 3 1 * *"), "Monthly on the 1st at 03:00 (0 3 1 * *)");
  assert.equal(backupModel.describeSchedule("5 6 22 * *"), "Monthly on the 22nd at 06:05 (5 6 22 * *)");
  assert.equal(backupModel.describeSchedule("@daily"), "Every day at 00:00 (@daily)");
  assert.equal(backupModel.describeSchedule("@weekly"), "Every Sunday at 00:00 (@weekly)");
  assert.equal(backupModel.describeSchedule("@monthly"), "Monthly on the 1st at 00:00 (@monthly)");
  for (const complex of ["*/15 * * * *", "0 4 31 * *", "0 4 1 * 1", "0 4 * 1 *", "0 4 * * 1-5", "@hourly", "0,30 4 * * *"]) {
    assert.equal(backupModel.describeSchedule(complex), complex);
  }
  const rows = backupModel.describePolicy({ enabled: true, schedule: "0 4 * * *" }, []);
  assert.deepEqual(rows.find(([k]) => k === "Schedule"), ["Schedule", "Every day at 04:00 (0 4 * * *)"]);
});

test("2020-10: History template puts live checks require JavaScript inside noscript", () => {
  const historyTemplate = fs.readFileSync(path.join(ROOT, "history_service/templates/dashboard.html"), "utf8");
  assert.match(historyTemplate, /id="history-collector-freshness"[^>]*>Last checked: page load\. Collector status snapshot\.<noscript>[^<]*JavaScript[^<]*<\/noscript><\/p>/);
  assert.match(historyTemplate, /id="history-overview-freshness"[^>]*>Last checked: page load\. Overview snapshot\.<noscript>[^<]*JavaScript[^<]*<\/noscript><\/p>/);
  const withoutNoscript = historyTemplate.replace(/<noscript>[\s\S]*?<\/noscript>/g, "");
  assert.doesNotMatch(withoutNoscript, /live checks require JavaScript/i);
});


