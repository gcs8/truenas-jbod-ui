"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { loadAdminFunctions: loadAdmin } = require("./helpers/admin_transport");

const ROOT = path.resolve(__dirname, "../..");
const ADMIN_TEMPLATE = fs.readFileSync(path.join(ROOT, "admin_service/templates/index.html"), "utf8");
const FIXTURE_SCRIPT = fs.readFileSync(path.join(ROOT, "scripts/build_ui_crawl_fixture.py"), "utf8");

function classList() {
  const set = new Set();
  return {
    add: (...names) => names.forEach((n) => set.add(n)),
    remove: (...names) => names.forEach((n) => set.delete(n)),
    toggle: (name, force) => (force === undefined ? (set.has(name) ? set.delete(name) : set.add(name)) : (force ? set.add(name) : set.delete(name))),
    contains: (name) => set.has(name),
  };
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

test("2020-3: Restore, History cleanup, and Move history are grouped in separate visual blocks", () => {
  const colStart = ADMIN_TEMPLATE.indexOf('<div class="backup-column">');
  const colEnd = ADMIN_TEMPLATE.indexOf('<section id="admin-section-systems"', colStart);
  const col = ADMIN_TEMPLATE.slice(colStart, colEnd);
  assert.match(col, /<h3>Restore<\/h3>/);
  assert.match(col, /<h3 id="admin-section-history">History cleanup<\/h3>/);
  assert.match(col, /<h3[^>]*>Move history<\/h3>/);
});

test("2020-8: schedules show plain words only for certain daily, weekly, and monthly times", () => {
  const backupModel = require("../../admin_service/static/admin_backup_model.js");
  assert.equal(typeof backupModel.describeSchedule, "function");
  assert.equal(backupModel.describeSchedule("0 4 * * *"), "Every day at 04:00 scheduler local time (0 4 * * *)");
  assert.equal(backupModel.describeSchedule("30 2 * * 0"), "Every Sunday at 02:30 scheduler local time (30 2 * * 0)");
  assert.equal(backupModel.describeSchedule("30 2 * * 7"), "Every Sunday at 02:30 scheduler local time (30 2 * * 7)");
  assert.equal(backupModel.describeSchedule("15 14 * * 1"), "Every Monday at 14:15 scheduler local time (15 14 * * 1)");
  assert.equal(backupModel.describeSchedule("0 3 1 * *"), "Monthly on day 1 at 03:00 scheduler local time (0 3 1 * *)");
  assert.equal(backupModel.describeSchedule("5 6 22 * *"), "Monthly on day 22 at 06:05 scheduler local time (5 6 22 * *)");
  assert.equal(backupModel.describeSchedule("@daily"), "Every day at 00:00 scheduler local time (@daily)");
  assert.equal(backupModel.describeSchedule("@weekly"), "Every Sunday at 00:00 scheduler local time (@weekly)");
  assert.equal(backupModel.describeSchedule("@monthly"), "Monthly on day 1 at 00:00 scheduler local time (@monthly)");
  for (const complex of ["*/15 * * * *", "0 4 31 * *", "0 4 1 * 1", "0 4 * 1 *", "0 4 * * 1-5", "@hourly", "0,30 4 * * *"]) {
    assert.equal(backupModel.describeSchedule(complex), complex);
  }
  const rows = backupModel.describePolicy({ enabled: true, schedule: "0 4 * * *", tz: "America/New_York" }, []);
  assert.deepEqual(rows.find(([k]) => k === "Schedule"), ["Schedule", "Every day at 04:00 America/New_York (0 4 * * *)"]);
});

test("2020-10: History template puts live checks require JavaScript inside noscript", () => {
  const historyTemplate = fs.readFileSync(path.join(ROOT, "history_service/templates/dashboard.html"), "utf8");
  assert.match(historyTemplate, /id="history-collector-freshness"[^>]*>Last checked: page load\. Collector status snapshot\.<noscript>[^<]*JavaScript[^<]*<\/noscript><\/p>/);
  assert.match(historyTemplate, /id="history-overview-freshness"[^>]*>Last checked: page load\. Overview snapshot\.<noscript>[^<]*JavaScript[^<]*<\/noscript><\/p>/);
  const withoutNoscript = historyTemplate.replace(/<noscript>[\s\S]*?<\/noscript>/g, "");
  assert.doesNotMatch(withoutNoscript, /live checks require JavaScript/i);
});

test("the unload comparison reads current timing fields and keeps credentials out of the baseline", () => {
  const input = { dataset: { runtimeBehaviorKey: "interval" }, value: "20" };
  const elements = { runtimeBehaviorFields: { querySelectorAll: () => [input] }, setupApiKey: { value: "" } };
  const state = { runtimeBehaviorBaseline: [{ key: "interval", value: 20 }] };
  let commands = ["synthetic-command"], typed = [];
  const api = loadAdmin(["handleBeforeUnload", "setupValues", "builderValues", "secretFields", "hasUnsavedRuntimeBehaviorChanges"], {
    elements, state, currentSetupPlatform: () => "core", backupLibrary: null,
    collectSetupPayload: () => ({ label: "Example", api_key: elements.setupApiKey.value, ssh_commands: commands }), storageViewEdits: () => typed,
  });
  state.setupBaseline = api.setupValues();
  state.builderBaseline = api.builderValues();
  const warns = () => {
    const event = new Event("beforeunload", { cancelable: true });
    api.handleBeforeUnload(event);
    return event.defaultPrevented;
  };
  assert.equal(warns(), false);
  input.value = "30";
  assert.equal(warns(), true);
  input.value = "20";
  assert.equal(warns(), false);
  elements.setupApiKey.value = "synthetic";
  assert.equal(warns(), true);
  assert.doesNotMatch(api.setupValues(), /synthetic/);
  elements.setupApiKey.value = "";
  commands = ["synthetic-commane"];
  assert.equal(warns(), true);
  commands = ["synthetic-command"];
  assert.equal(warns(), false);
  typed = [["a field with the focus", "text"]];
  assert.equal(warns(), true);
});
