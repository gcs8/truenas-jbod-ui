"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const SCRIPT_PATH = path.resolve(__dirname, "../../admin_service/static/admin.js");
const SOURCE = [path.resolve(__dirname, "../../admin_service/static/admin_profile_model.js"), SCRIPT_PATH].map((file) => fs.readFileSync(file, "utf8")).join("\n");
const PRESERVE_SECRET_SENTINEL = "__TRUENAS_JBOD_KEEP_EXISTING_VALUE__";

function sourceBetween(startMarker, endMarker) {
  const start = SOURCE.indexOf(startMarker);
  assert.notEqual(start, -1, `missing start marker: ${startMarker}`);
  const end = SOURCE.indexOf(endMarker, start);
  assert.notEqual(end, -1, `missing end marker: ${endMarker}`);
  return SOURCE.slice(start, end);
}

function loadFunctions(snippets, names, bindings = {}) {
  const context = vm.createContext({
    URLSearchParams,
    console,
    setTimeout,
    clearTimeout,
    ...bindings,
  });
  vm.runInContext(
    `${snippets.join("\n")}\nglobalThis.__tested = { ${names.join(", ")} };`,
    context,
    { filename: "admin.js" }
  );
  return context.__tested;
}

class FakeField {
  constructor({ kind = "input", value = "" } = {}) {
    this.kind = kind;
    this.value = value;
    this.checked = false;
    this.listeners = new Map();
  }

  addEventListener(name, listener) {
    const listeners = this.listeners.get(name) || [];
    listeners.push(listener);
    this.listeners.set(name, listeners);
  }

  matches(selector) {
    if (selector === "select") {
      return this.kind === "select";
    }
    if (selector === "input[type='checkbox'], select") {
      return this.kind === "checkbox" || this.kind === "select";
    }
    return false;
  }

  dispatch(name) {
    for (const listener of this.listeners.get(name) || []) {
      listener({ target: this });
    }
  }
}

function sparseElements(values = {}) {
  return new Proxy(
    { adminViewButtons: [], adminViewSwitches: [], ...values },
    { get: (target, property) => target[property] ?? null }
  );
}

const bindEventsSource = sourceBetween(
  "  function bindEvents() {",
  "\n  if (elements.backupExportStopToggle)"
);

test("storage-view text inputs keep the user's draft until change", () => {
  const viewId = new FakeField({ value: "Front-Bays" });
  const serials = new FakeField({ value: "disk-a,\n" });
  const slotLabels = new FakeField({ value: "0" });
  let saves = 0;
  const elements = sparseElements({
    setupStorageViewId: viewId,
    setupStorageViewSerials: serials,
    setupStorageViewSlotLabels: slotLabels,
  });
  const document = { querySelectorAll: () => [] };
  const window = { addEventListener: () => {}, location: { search: "" } };
  const saveStorageViewEditorToState = () => {
    saves += 1;
    viewId.value = viewId.value.toLowerCase();
    serials.value = "disk-a";
    slotLabels.value = "";
  };
  const { bindEvents } = loadFunctions([bindEventsSource], ["bindEvents"], {
    document,
    elements,
    saveStorageViewEditorToState,
    state: { storageViewTemplates: [], sshKeys: [] },
    window,
  });
  bindEvents();

  viewId.dispatch("input");
  serials.dispatch("input");
  slotLabels.dispatch("input");

  assert.equal(saves, 0);
  assert.equal(viewId.value, "Front-Bays");
  assert.equal(serials.value, "disk-a,\n");
  assert.equal(slotLabels.value, "0");

  serials.dispatch("change");
  assert.equal(saves, 1);
});

test("Quantastor HA label drafts are not trimmed or rerendered on input", () => {
  const label = new FakeField({ value: "Node " });
  let syncs = 0;
  let renders = 0;
  const elements = sparseElements();
  const document = { querySelectorAll: () => [label] };
  const window = { addEventListener: () => {}, location: { search: "" } };
  const syncHaNodesFromInputs = () => {
    syncs += 1;
    label.value = label.value.trim();
  };
  const renderQuantastorHaSection = () => {
    renders += 1;
  };
  const { bindEvents } = loadFunctions([bindEventsSource], ["bindEvents"], {
    document,
    elements,
    renderQuantastorHaSection,
    state: { storageViewTemplates: [], sshKeys: [] },
    syncHaNodesFromInputs,
    window,
  });
  bindEvents();

  label.dispatch("input");
  assert.equal(syncs, 0);
  assert.equal(renders, 0);
  assert.equal(label.value, "Node ");

  label.dispatch("change");
  assert.equal(syncs, 1);
  assert.equal(renders, 1);
});

test("Quantastor HA normalization preserves distinct label-only rows", () => {
  const normalizeHaSource = sourceBetween(
    "  function normalizeHaNode(rawNode) {",
    "\n  function haNodeFieldValue"
  );
  const { normalizeHaNodes } = loadFunctions([normalizeHaSource], ["normalizeHaNodes"]);

  const nodes = normalizeHaNodes([
    { label: "Node Alpha" },
    { label: "Node Beta" },
  ]);

  assert.deepEqual(JSON.parse(JSON.stringify(nodes)), [
    { system_id: "", label: "Node Alpha", host: "" },
    { system_id: "", label: "Node Beta", host: "" },
  ]);
});

test("storage-view normalization preserves an explicitly empty label", () => {
  const helpers = sourceBetween("  function slugify", "\n  function parseSlotLabelsText");
  const normalizeStorageViewSource = sourceBetween(
    "  function normalizeStorageView(rawView",
    "\n  function normalizeStorageViews"
  );
  const template = {
    id: "manual-4",
    kind: "manual",
    default_id: "manual-view",
    default_label: "Manual View",
  };
  const state = { storageViewTemplates: [template] };
  const getStorageViewTemplate = (templateId) =>
    state.storageViewTemplates.find((item) => item.id === templateId) || null;
  const { normalizeStorageView } = loadFunctions(
    [helpers, normalizeStorageViewSource],
    ["normalizeStorageView"],
    { getStorageViewTemplate, state }
  );

  const normalized = normalizeStorageView({
    id: "manual-view",
    label: "",
    template_id: "manual-4",
  });

  assert.equal(normalized.label, "");
});

test("setup collection preserves saved SSH secrets and configured timeout", () => {
  const collectSecretSource = sourceBetween(
    "  function collectSecretField",
    "\n  function renderHistoryMaintenance"
  );
  const collectSetupSource = sourceBetween(
    "  function collectSetupPayload",
    "\n  async function discoverQuantastorHaNodes"
  );
  const savedSystem = {
    id: "saved-esxi",
    ssh_password_configured: true,
    ssh_timeout_seconds: 240,
  };
  const elements = sparseElements({
    setupPlatform: { value: "esxi" },
    setupSshEnabled: { checked: true },
    setupSshHost: { value: "192.0.2.25" },
    setupSshKeyMode: { value: "none" },
    setupSshUser: { value: "root" },
    setupSystemId: { value: "saved-esxi" },
    setupTruenasHost: { value: "" },
    setupSshPort: { value: "22" },
    setupSshPassword: { value: "" },
    setupSshKnownHosts: { value: "/app/data/known_hosts" },
    setupSshStrictHostKey: { checked: true },
  });
  const state = { loadedSystemId: "saved-esxi", storageViews: [] };
  const bindings = {
    PRESERVE_SECRET_SENTINEL,
    collectSshCommandUpdate: () => ({
      ssh_commands: [],
      ssh_commands_action: "preserve",
      ssh_commands_source_system_id: "saved-esxi",
    }),
    collectTlsServerName: () => null,
    currentQuantastorHaNodes: () => [],
    currentSetupPlatform: () => "esxi",
    elements,
    getSystemById: () => savedSystem,
    isEditingLoadedSystem: () => true,
    normalizeConnectionHost: (value) => String(value || "").trim(),
    normalizeKeyMode: (value) => value,
    platformSupportsSavedSudo: () => false,
    recommendedSshUserForPlatform: () => "root",
    savedSecretConfigured: (system, configuredKey, legacyKey) =>
      Boolean(system && (system[configuredKey] || system[legacyKey])),
    setupPlatformUsesBmcOnlyHost: () => false,
    setupPlatformUsesSshOnlyHost: () => true,
    state,
  };
  const { collectSetupPayload } = loadFunctions(
    [collectSecretSource, collectSetupSource],
    ["collectSetupPayload"],
    bindings
  );

  const payload = collectSetupPayload({ preserveRedactedSecrets: true });

  assert.equal(payload.ssh_password, PRESERVE_SECRET_SENTINEL);
  assert.equal(payload.ssh_timeout_seconds, 240);
  assert.equal(payload.ssh_commands_action, "preserve");
  assert.equal(payload.ssh_commands_source_system_id, "saved-esxi");
});

test("a clone sends its source system id whatever happens to the SSH commands", () => {
  const collectSecretSource = sourceBetween(
    "  function collectSecretField",
    "\n  function renderHistoryMaintenance"
  );
  const collectSetupSource = sourceBetween(
    "  function collectSetupPayload",
    "\n  async function discoverQuantastorHaNodes"
  );
  // `ssh_commands_source_system_id` is null for every case below: the operator
  // replaced or defaulted the command box, so the SSH handle is gone. The
  // clone handle must survive that, otherwise the server cannot tell which of
  // several systems on one endpoint this entry was cloned from.
  const sshUpdates = {
    replaced: {
      ssh_commands: ["echo replaced"],
      ssh_commands_action: "replace",
      ssh_commands_source_system_id: null,
    },
    defaulted: {
      ssh_commands: [],
      ssh_commands_action: "default",
      ssh_commands_source_system_id: null,
    },
  };
  const collectFor = (sshUpdate, { loadedSystemId, systemId }) => {
    const elements = sparseElements({
      setupPlatform: { value: "scale" },
      setupSshEnabled: { checked: false },
      setupSshKeyMode: { value: "none" },
      setupSystemId: { value: systemId },
      setupTruenasHost: { value: "https://nas.example.test" },
      setupSshPort: { value: "22" },
      setupSshStrictHostKey: { checked: true },
    });
    const state = { loadedSystemId, storageViews: [] };
    const { collectSetupPayload } = loadFunctions(
      [collectSecretSource, collectSetupSource],
      ["collectSetupPayload"],
      {
        PRESERVE_SECRET_SENTINEL,
        collectSshCommandUpdate: () => ({ ...sshUpdate }),
        collectTlsServerName: () => null,
        currentQuantastorHaNodes: () => [],
        currentSetupPlatform: () => "scale",
        elements,
        getSystemById: () => null,
        isEditingLoadedSystem: () => false,
        normalizeConnectionHost: (value) => String(value || "").trim(),
        normalizeKeyMode: (value) => value,
        platformSupportsSavedSudo: () => false,
        recommendedSshUserForPlatform: () => "jbodmap",
        savedSecretConfigured: () => false,
        setupPlatformUsesBmcOnlyHost: () => false,
        setupPlatformUsesSshOnlyHost: () => false,
        state,
      }
    );
    return collectSetupPayload({ preserveRedactedSecrets: false });
  };

  for (const [label, sshUpdate] of Object.entries(sshUpdates)) {
    const clone = collectFor(sshUpdate, {
      loadedSystemId: "saved-jsonrpc",
      systemId: "scale-clone",
    });
    assert.equal(clone.ssh_commands_source_system_id, null, label);
    assert.equal(clone.clone_source_system_id, "saved-jsonrpc", label);
    assert.equal(clone.replace_existing, false, label);
  }

  // A re-save under the same id is not a clone, so there is nothing to inherit.
  const resave = collectFor(sshUpdates.replaced, {
    loadedSystemId: "saved-jsonrpc",
    systemId: "saved-jsonrpc",
  });
  assert.equal(resave.clone_source_system_id, null);
  assert.equal(resave.replace_existing, true);

  // Start Fresh clears state.loadedSystemId, so a brand new system sends none.
  const fresh = collectFor(sshUpdates.defaulted, {
    loadedSystemId: null,
    systemId: "brand-new",
  });
  assert.equal(fresh.clone_source_system_id, null);
});

test("Quantastor discovery uses canonical preserved secrets and SSH timeout", async () => {
  const discoverSource = sourceBetween(
    "  function setupDraftSnapshot",
    "\n  function resolveBootstrapServiceKey"
  );
  const collectOptions = [];
  let requestBody;
  const banners = [];
  const setupPayload = {
    system_id: "saved-quantastor",
    truenas_host: "https://192.0.2.30",
    api_user: "admin",
    api_password: PRESERVE_SECRET_SENTINEL,
    verify_ssl: true,
    tls_ca_bundle_path: null,
    tls_server_name: null,
    ssh_enabled: true,
    ssh_host: "192.0.2.31",
    ssh_port: 22,
    ssh_user: "svc",
    ssh_key_path: null,
    ssh_password: PRESERVE_SECRET_SENTINEL,
    ssh_strict_host_key_checking: true,
    ssh_timeout_seconds: 45,
    ha_nodes: [],
  };
  const elements = sparseElements({
    setupHaEnabled: { checked: true },
    setupTruenasHost: { value: setupPayload.truenas_host },
    setupApiUser: { value: setupPayload.api_user },
    setupApiPassword: { value: "", focus() {} },
    setupVerifySsl: { checked: true },
  });
  const state = { haNodes: [], haNodesLoading: false };
  const { discoverQuantastorHaNodes } = loadFunctions(
    [discoverSource, sourceBetween("  function requireMutationResult", "\n  async function fetchJson"),
      sourceBetween("  function adminRequestError", "\n  function classifyTransportFailure")],
    ["discoverQuantastorHaNodes"],
    {
      collectSetupPayload: (options) => {
        collectOptions.push(options);
        return setupPayload;
      },
      collectTlsServerName: () => null,
      currentSetupPlatform: () => "quantastor",
      elements,
      fetchJson: async (_url, options) => {
        requestBody = JSON.parse(options.body);
        return { ok: true, nodes: [], host_discovery: { attempted: false, ok: true } };
      },
      normalizeHaNodes: (nodes) => nodes,
      renderQuantastorHaSection: () => {},
      renderStorageViews: () => {},
      setBanner: (message, kind) => banners.push({ message, kind }),
      state,
      syncHaNodesFromInputs: () => {},
    }
  );

  await discoverQuantastorHaNodes();

  assert.deepEqual(JSON.parse(JSON.stringify(collectOptions[0])), { preserveRedactedSecrets: true });
  assert.deepEqual(collectOptions.slice(1), [undefined, undefined], "local comparisons do not request preservation authority");
  assert.equal(requestBody.system_id, "saved-quantastor");
  assert.equal(requestBody.api_password, PRESERVE_SECRET_SENTINEL);
  assert.equal(requestBody.ssh_password, PRESERVE_SECRET_SENTINEL);
  assert.equal(requestBody.ssh_timeout_seconds, 45);
  assert.equal(banners.at(-1).kind, "success", "the response path must finish, not swallow a missing helper");
  assert.equal(state.setupDirty, undefined, "unchanged node discovery is not a submitted-value edit");

  setupPayload.api_password = null;
  requestBody = undefined;
  await discoverQuantastorHaNodes();
  assert.equal(requestBody, undefined, "no discovery request without an API password visible to Admin");
  assert.equal(state.haNodesLoading, false);
  assert.match(banners.at(-1).message, /enter .*API password/i);
});

test("failed ESXi install refreshes packages before restoring controls", async () => {
  const installSource = sourceBetween(
    "  async function installEsxiHostPrepPackage() {",
    "\n  async function inspectTlsCertificate"
  );
  const installButton = { disabled: false };
  const state = {
    esxiHostPrep: {
      staged_packages: [{ token: "dead-token", filename: "vendor.vib" }],
    },
  };
  let refreshCalls = 0;
  const { installEsxiHostPrepPackage } = loadFunctions(
    [installSource],
    ["installEsxiHostPrepPackage"],
    {
      collectEsxiHostPrepInstallPayload: () => ({
        host: "192.0.2.25",
        upload_token: "dead-token",
      }),
      currentStagedEsxiHostPrepPackages: () => state.esxiHostPrep.staged_packages,
      elements: sparseElements({
        setupEsxiHostPrepInstallButton: installButton,
        setupEsxiHostPrepResult: { textContent: "" },
      }),
      fetchJson: async () => {
        throw new Error("synthetic install failure");
      },
      getSelectedEsxiHostPrepPackage: () => ({
        token: "dead-token",
        filename: "vendor.vib",
      }),
      refreshState: async () => {
        refreshCalls += 1;
        state.esxiHostPrep.staged_packages = [];
      },
      renderEsxiHostPrepPackages: () => {},
      setBanner: () => {},
      state,
      syncEsxiHostPrepFields: () => {
        installButton.disabled = state.esxiHostPrep.staged_packages.length === 0;
      },
    }
  );

  await installEsxiHostPrepPackage();

  assert.equal(refreshCalls, 1);
  assert.deepEqual(state.esxiHostPrep.staged_packages, []);
  assert.equal(installButton.disabled, true);
});

test("admin view-order helpers combine live entries and move them accessibly", () => {
  const helpersSource = sourceBetween(
    "  function orderedAdminViewEntries(",
    "\n  function renderViewOrderEditor"
  );
  const { orderedAdminViewEntries, moveAdminViewOrder } = loadFunctions(
    [helpersSource],
    ["orderedAdminViewEntries", "moveAdminViewOrder"],
  );
  const entries = orderedAdminViewEntries(
    [{ id: "enc-a", label: "Enclosure A" }, { id: "enc-b", label: "Enclosure B" }],
    [
      { id: "boot", label: "Boot devices", enabled: true, render: { show_in_main_ui: true } },
      { id: "hidden", label: "Hidden", enabled: true, render: { show_in_main_ui: false } },
    ],
    ["view:boot", "enclosure:retired", "enclosure:enc-b"],
  );

  assert.deepEqual(
    JSON.parse(JSON.stringify(entries.map((entry) => entry.key))),
    ["view:boot", "enclosure:enc-b", "enclosure:enc-a"],
  );
  assert.deepEqual(
    JSON.parse(JSON.stringify(moveAdminViewOrder(entries, "view:boot", 1))),
    ["enclosure:enc-b", "view:boot", "enclosure:enc-a"],
  );
});

test("admin view-order moves preserve unloaded enclosure keys", () => {
  const helpersSource = sourceBetween(
    "  function orderedAdminViewEntries(",
    "\n  function renderViewOrderEditor"
  );
  const { orderedAdminViewEntries, moveAdminViewOrder } = loadFunctions(
    [helpersSource],
    ["orderedAdminViewEntries", "moveAdminViewOrder"],
  );
  const savedOrder = ["enclosure:enc-a", "view:boot", "enclosure:enc-b", "view:nvme"];
  const entries = orderedAdminViewEntries(
    [],
    [
      { id: "boot", label: "Boot devices", enabled: true, render: { show_in_main_ui: true } },
      { id: "nvme", label: "NVMe carrier", enabled: true, render: { show_in_main_ui: true } },
    ],
    savedOrder,
  );

  assert.deepEqual(
    JSON.parse(JSON.stringify(moveAdminViewOrder(entries, "view:boot", 1, savedOrder))),
    ["enclosure:enc-a", "view:nvme", "enclosure:enc-b", "view:boot"],
  );
});

test("admin view-order editor shows the automatic order and waits for it", () => {
  const escapeSource = sourceBetween("  function escapeHtml(value) {", "\n  function setBanner");
  const helpersSource = sourceBetween(
    "  function orderedAdminViewEntries(",
    "\n  function renderViewOrderEditor"
  );
  const renderSource = sourceBetween(
    "  function renderViewOrderEditor() {",
    "\n  function renderStorageViewList"
  );
  const elements = sparseElements({
    setupViewOrderList: { innerHTML: "" },
    setupViewOrderStatus: { textContent: "" },
    setupViewOrderResetButton: { disabled: false },
  });
  const state = {
    storageViews: [{ id: "boot", label: "Boot devices", enabled: true, render: { show_in_main_ui: true } }],
    viewOrder: [],
  };
  let automaticOrder = null;
  const { renderViewOrderEditor } = loadFunctions(
    [escapeSource, helpersSource, renderSource],
    ["renderViewOrderEditor"],
    {
      elements,
      state,
      // Discovery order puts the empty shelf first.
      currentLiveEnclosures: () => [{ id: "enc-a", label: "Empty shelf" }, { id: "enc-b", label: "Full shelf" }],
      currentAutomaticViewOrder: () => automaticOrder,
    },
  );
  const rows = () => [...elements.setupViewOrderList.innerHTML.matchAll(/data-view-order-entry="([^"]+)"/g)]
    .map((match) => match[1]);
  const enabledMoves = () => (elements.setupViewOrderList.innerHTML.match(/">(?:Up|Down)<\/button>/g) || []).length;

  renderViewOrderEditor();
  assert.equal(enabledMoves(), 0, "discovery order is not offered for reordering");
  assert.match(elements.setupViewOrderStatus.textContent, /once live enclosures load/);

  automaticOrder = ["enclosure:enc-b", "view:boot", "enclosure:enc-a"];
  renderViewOrderEditor();
  assert.deepEqual(rows(), automaticOrder);
  assert.equal(enabledMoves(), 4);

  state.viewOrder = ["view:boot"];
  renderViewOrderEditor();
  assert.deepEqual(rows(), ["view:boot", "enclosure:enc-b", "enclosure:enc-a"]);
});

test("renaming a storage view rewrites its saved view-order key in place", () => {
  const saveSource = sourceBetween(
    "  function saveStorageViewEditorToState() {",
    "\n  function currentStorageViewSystemId"
  );
  const storageView = {
    id: "old-id",
    label: "Old label",
    template_id: "manual-4",
    kind: "manual",
    order: 10,
    enabled: true,
    render: { show_in_main_ui: true, show_in_admin_ui: true, default_collapsed: false },
    binding: { mode: "auto" },
  };
  const state = {
    storageViews: [storageView],
    viewOrder: ["enclosure:enc-a", "view:old-id", "enclosure:enc-b"],
  };
  const elements = sparseElements({
    setupStorageViewId: { value: "new-id" },
    setupStorageViewLabel: { value: "New label" },
    setupStorageViewTemplateSelect: { value: "manual-4" },
    setupStorageViewOrder: { value: "10" },
    setupStorageViewEnabled: { checked: true },
    setupStorageViewShowMain: { checked: true },
    setupStorageViewCollapsed: { checked: false },
    setupStorageViewBindingMode: { value: "auto" },
  });
  const { saveStorageViewEditorToState } = loadFunctions(
    [saveSource],
    ["saveStorageViewEditorToState"],
    {
      elements,
      flushStorageViewRender: () => {},
      storageViewEditorValues: () => new Map(),
      getStorageViewTemplate: () => ({ kind: "manual" }),
      nextStorageViewOrder: () => 20,
      parseSlotLabelsText: () => ({}),
      describeUnknownSlotLabelBays: () => "",
      orderedStorageViewSlotIndices: () => [],
      parseSlotSizesText: () => ({}),
      profileSlotNumberBase: (value, fallback = 0) => (value === null || value === undefined || value === "" ? fallback : Number(value)),
      splitDelimitedLines: () => [],
      state,
      storageViewSlotNumberBase: () => 1,
      uniqueStorageViewId: (value) => value,
      updateSelectedStorageView: (mutator) => mutator(storageView),
    }
  );

  saveStorageViewEditorToState();

  assert.deepEqual(
    JSON.parse(JSON.stringify(state.viewOrder)),
    ["enclosure:enc-a", "view:new-id", "enclosure:enc-b"],
  );
});

test("deleting a storage view removes its saved view-order key", () => {
  const deleteSource = sourceBetween(
    "  function deleteSelectedStorageView() {",
    "\n  function duplicateSelectedStorageView"
  );
  const state = {
    selectedStorageViewId: "retired-view",
    storageViews: [
      { id: "retired-view" },
      { id: "kept-view" },
    ],
    viewOrder: ["enclosure:enc-a", "view:retired-view", "view:kept-view"],
  };
  const { deleteSelectedStorageView } = loadFunctions(
    [deleteSource, sourceBetween("  function adoptGeneratedStorageViews(", "\n  function updateSelectedStorageView")],
    ["deleteSelectedStorageView"],
    { renderStorageViews: () => {}, state }
  );

  deleteSelectedStorageView();

  assert.deepEqual(
    JSON.parse(JSON.stringify(state.viewOrder)),
    ["enclosure:enc-a", "view:kept-view"],
  );
});

test("ESXi host prep uses canonical preserved secrets and configured timeout", () => {
  const collectEsxiSource = sourceBetween(
    "  function collectEsxiHostPrepInstallPayload",
    "\n  async function readJsonResponse"
  );
  let collectOptions;
  const setupPayload = {
    system_id: "saved-esxi",
    platform: "esxi",
    ssh_enabled: true,
    ssh_host: "192.0.2.25",
    ssh_port: 22,
    ssh_user: "root",
    ssh_key_path: null,
    ssh_password: PRESERVE_SECRET_SENTINEL,
    ssh_strict_host_key_checking: true,
    ssh_timeout_seconds: 240,
  };
  const { collectEsxiHostPrepInstallPayload } = loadFunctions(
    [collectEsxiSource],
    ["collectEsxiHostPrepInstallPayload"],
    {
      collectSetupPayload: (options) => {
        collectOptions = options;
        return setupPayload;
      },
      getSelectedEsxiHostPrepPackage: () => ({ token: "package-token" }),
      platformSupportsEsxiHostPrep: () => true,
    }
  );

  const payload = collectEsxiHostPrepInstallPayload();

  assert.deepEqual(JSON.parse(JSON.stringify(collectOptions)), { preserveRedactedSecrets: true });
  assert.equal(payload.system_id, "saved-esxi");
  assert.equal(payload.password, PRESERVE_SECRET_SENTINEL);
  assert.equal(payload.timeout_seconds, 240);
});

// #953: the Primary Chassis that admin generates for a system with no saved
// views is shown in the editor but is not the user's choice. It must not be
// saved, with its layout pinned, until the user changes the views.
function generatedViewState() {
  return {
    selectedStorageViewId: "primary-chassis",
    autoStorageViews: true,
    storageViews: [
      { id: "primary-chassis", label: "Primary Chassis", kind: "ses_enclosure", template_id: "ses-auto",
        profile_id: "", order: 10, enabled: true, generated: true,
        render: { show_in_main_ui: true, show_in_admin_ui: true, default_collapsed: false },
        binding: { mode: "auto" } },
      { id: "embedded-boot-media", label: "Embedded Boot Media", kind: "boot_devices",
        template_id: "embedded-boot-media-1", profile_id: "", order: 30, enabled: true, generated: true,
        render: { show_in_main_ui: true, show_in_admin_ui: true, default_collapsed: true },
        binding: { mode: "auto", device_names: ["boot"] } },
    ],
    viewOrder: [],
  };
}

function collectPayloadFor(state, fieldOverrides = {}) {
  const collectSecretSource = sourceBetween(
    "  function collectSecretField",
    "\n  function renderHistoryMaintenance"
  );
  const collectSetupSource = sourceBetween(
    "  function collectSetupPayload",
    "\n  async function discoverQuantastorHaNodes"
  );
  const elements = sparseElements({
    setupPlatform: { value: "core" },
    setupSystemId: { value: "fresh-core" },
    setupSystemLabel: { value: "Fresh CORE" },
    setupTruenasHost: { value: "https://core.example.test" },
    setupSshEnabled: { checked: false },
    setupSshKeyMode: { value: "none" },
    ...fieldOverrides,
  });
  const { collectSetupPayload } = loadFunctions(
    [collectSecretSource, collectSetupSource],
    ["collectSetupPayload"],
    {
      PRESERVE_SECRET_SENTINEL,
      collectSshCommandUpdate: () => ({ ssh_commands: [], ssh_commands_action: "default" }),
      collectTlsServerName: () => null,
      currentQuantastorHaNodes: () => [],
      currentSetupPlatform: () => "core",
      elements,
      getSystemById: () => null,
      isEditingLoadedSystem: () => false,
      normalizeConnectionHost: (value) => String(value || "").trim(),
      normalizeKeyMode: (value) => value,
      platformSupportsSavedSudo: () => false,
      recommendedSshUserForPlatform: () => "root",
      savedSecretConfigured: () => false,
      setupPlatformUsesBmcOnlyHost: () => false,
      setupPlatformUsesSshOnlyHost: () => false,
      state,
    }
  );
  return JSON.parse(JSON.stringify(collectSetupPayload()));
}

test("Proxmox enrollment sends only token-file credentials and no chassis or SSH", () => {
  const pin = "ac".repeat(32);
  const payload = collectPayloadFor(generatedViewState(), {
    setupPlatform: { value: "proxmox" }, setupProxmoxToken: { value: "viewer@pve!inventory" },
    setupProxmoxPin: { value: pin }, setupSshEnabled: { checked: true }, setupBmcEnabled: { checked: true },
  });
  assert.equal(payload.token_id, "viewer@pve!inventory");
  assert.equal(payload.token_secret_file, null);
  assert.equal(payload.tls_leaf_sha256, pin);
  assert.equal(payload.verify_ssl, true);
  assert.equal(payload.api_password, null);
  assert.equal(payload.ssh_enabled, false);
  assert.equal(payload.bmc_enabled, false);
  assert.deepEqual(payload.storage_views, []);
});

test("saving an untouched generated Primary Chassis sends no storage views", () => {
  const payload = collectPayloadFor(generatedViewState());

  assert.deepEqual(payload.storage_views, []);
  assert.equal(payload.auto_storage_views, true);
});

test("normalizing a storage view keeps the generated marker", () => {
  const normalizeSource = sourceBetween(
    "  function normalizeStorageView(",
    "\n  function createStorageViewFromTemplate"
  );
  const { normalizeStorageViews } = loadFunctions(
    [normalizeSource],
    ["normalizeStorageViews"],
    {
      getStorageViewTemplate: () => null,
      normalizeSlotLabelMap: () => ({}),
      normalizeSlotSizeMap: () => ({}),
      slugify: (value) => String(value),
      state: { storageViewTemplates: [] },
    }
  );

  const [generated, saved] = normalizeStorageViews([
    { id: "primary-chassis", label: "Primary Chassis", kind: "ses_enclosure", template_id: "ses-auto", generated: true, order: 10 },
    { id: "front", label: "Front", kind: "ses_enclosure", template_id: "ses-auto", order: 20 },
  ]);
  assert.equal(generated.generated, true);
  assert.equal(saved.generated, false);
});

test("deleting the generated Primary Chassis keeps it deleted on the next save", () => {
  const deleteSource = sourceBetween(
    "  function deleteSelectedStorageView() {",
    "\n  function duplicateSelectedStorageView"
  );
  const state = generatedViewState();
  const { deleteSelectedStorageView } = loadFunctions(
    [deleteSource, sourceBetween("  function adoptGeneratedStorageViews(", "\n  function updateSelectedStorageView")],
    ["deleteSelectedStorageView"],
    { renderStorageViews: () => {}, state }
  );

  deleteSelectedStorageView();

  // The other generated view the user kept is now a saved view, so the next
  // load does not generate Primary Chassis again, and nothing pins a layout
  // the user never chose.
  const payload = collectPayloadFor(state);
  assert.deepEqual(payload.storage_views.map((view) => view.id), ["embedded-boot-media"]);
  assert.ok(payload.storage_views.every((view) => view.profile_id === null));
});

test("deleting the only generated view stores the no-generated-views marker", () => {
  const deleteSource = sourceBetween(
    "  function deleteSelectedStorageView() {",
    "\n  function duplicateSelectedStorageView"
  );
  const state = generatedViewState();
  state.storageViews = state.storageViews.filter((view) => view.id === "primary-chassis");
  const { deleteSelectedStorageView } = loadFunctions(
    [deleteSource, sourceBetween("  function adoptGeneratedStorageViews(", "\n  function updateSelectedStorageView")],
    ["deleteSelectedStorageView"],
    { renderStorageViews: () => {}, state }
  );

  deleteSelectedStorageView();

  const payload = collectPayloadFor(state);
  assert.deepEqual(payload.storage_views, []);
  assert.equal(payload.auto_storage_views, false);
});

test("deleting every saved view keeps the system without generated views", () => {
  const deleteSource = sourceBetween(
    "  function deleteSelectedStorageView() {",
    "\n  function duplicateSelectedStorageView"
  );
  const state = {
    selectedStorageViewId: "primary-chassis",
    autoStorageViews: true,
    storageViews: [
      { id: "primary-chassis", label: "Primary Chassis", kind: "ses_enclosure", template_id: "ses-auto",
        profile_id: "supermicro-ssg-6048r-front-24", order: 10, enabled: true, generated: false },
    ],
    viewOrder: [],
  };
  const { deleteSelectedStorageView } = loadFunctions(
    [deleteSource, sourceBetween("  function adoptGeneratedStorageViews(", "\n  function updateSelectedStorageView")],
    ["deleteSelectedStorageView"],
    { renderStorageViews: () => {}, state }
  );

  deleteSelectedStorageView();

  assert.equal(collectPayloadFor(state).auto_storage_views, false);
});

test("editing a generated view saves the generated views without a pinned layout", () => {
  const updateSource = sourceBetween(
    "  function adoptGeneratedStorageViews(",
    "\n  function saveStorageViewEditorToState"
  );
  const state = generatedViewState();
  const { updateSelectedStorageView } = loadFunctions(
    [updateSource],
    ["updateSelectedStorageView"],
    {
      getSelectedStorageView: () => state.storageViews.find((view) => view.id === state.selectedStorageViewId),
      normalizeStorageViews: (views) => views,
      renderStorageViews: () => {},
      state,
    }
  );

  updateSelectedStorageView((view) => {
    view.label = "Front Shelf";
  });

  const payload = collectPayloadFor(state);
  assert.deepEqual(payload.storage_views.map((view) => view.id), ["primary-chassis", "embedded-boot-media"]);
  assert.equal(payload.storage_views[0].label, "Front Shelf");
  assert.equal(payload.storage_views[0].profile_id, null);
});

test("loading a system restores its generated-view setting", () => {
  const loadSource = sourceBetween(
    "  function loadSystemIntoForm(system) {",
    "\n    if (elements.setupSystemLabel) {"
  );
  const state = {};
  const { loadSystemIntoForm } = loadFunctions(
    [`${loadSource}\n  }`],
    ["loadSystemIntoForm"],
    {
      normalizeHaNodes: (nodes) => nodes,
      replaceStorageViewState: (views) => {
        state.storageViews = views;
      },
      retireAdminEditorControls: () => {},
      state,
      // The selects cleared before the storage views render (#952).
      elements: {},
    }
  );

  loadSystemIntoForm({ id: "emptied-core", storage_views: [], auto_storage_views: false });
  assert.equal(state.autoStorageViews, false);
  loadSystemIntoForm({ id: "fresh-core", storage_views: [] });
  assert.equal(state.autoStorageViews, true);
});

// #1032 and #1034 load the real functions by name; stubs cover only rendering
// helpers and selection lookups.
function namedFunctions(...names) {
  return names.map((name) => {
    const match = SOURCE.match(new RegExp(`^  (?:async )?function ${name}\\([\\s\\S]*?^  }`, "m"));
    assert.ok(match, `function ${name} must exist`);
    return match[0];
  });
}

function namedConstant(name) {
  const match = SOURCE.match(new RegExp(`^  const ${name} = [\\s\\S]*?^  };`, "m"));
  assert.ok(match, `constant ${name} must exist`);
  return match[0];
}

function builderField(value = "") {
  return {
    value, textContent: "", innerHTML: "", disabled: false, title: "", dataset: {}, style: {},
    classList: { add() {}, remove() {}, toggle() {} },
  };
}

function profileBuilderHarness(values) {
  const sourceProfile = { id: "synthetic-base", label: "Synthetic Base", rows: 1, columns: 1, slot_count: 1, slot_layout: [[0]] };
  const elements = new Proxy({
    profileBuilderPreviewSummary: builderField(), profileBuilderPreviewGrid: builderField(),
    profileBuilderPreviewMeta: builderField(), profileBuilderPreviewBadge: builderField(),
    profileBuilderDeleteButton: builderField(), profileBuilderBadge: builderField(),
    profileBuilderOrdering: builderField("source-layout"), profileBuilderLayoutEditor: builderField(),
    profileBuilderResult: builderField(), profileBuilderLabel: builderField("Synthetic Copy"),
    profileBuilderId: builderField("synthetic-copy"), profileBuilderRows: builderField(values.rows),
    profileBuilderColumns: builderField(values.columns), profileBuilderSlotCount: builderField(values.slots),
  }, { get: (target, key) => target[key] ?? null });
  const banners = [];
  const requests = [];
  const api = loadFunctions(
    [
      namedConstant("BUILDER_ORDERING_LABELS"),
      ...namedFunctions(
        "builderOrderingLabel", "countSlots", "buildRectangularProfileLayout",
        "profileSlotNumberBase", "formatProfileSlotLabel", "setProfileBuilderSlotNumberBase",
        "serializeProfileLayoutText",
        "parseProfileLayoutText", "layoutsEqual", "detectGeneratedLayoutOrdering", "buildProfileRows",
        "currentBuilderOrdering", "resolveBuilderDraftLayout", "readProfileBuilderDraft",
        "builderDraftUsesSourceLayout", "renderProfileBuilder", "profileReferenceCount",
        "describeProfileReferences", "lockActionsIfStopped", "saveCustomProfile",
      ),
    ],
    ["renderProfileBuilder", "saveCustomProfile"],
    {
      state: { profiles: [sourceProfile], loadedBuilderProfileId: "" },
      elements,
      currentBuilderSourceProfile: () => sourceProfile,
      suggestedCustomProfileId: () => "synthetic-copy",
      parseRowGroupsText: () => [],
      profileRowGroupsText: () => "",
      getProfileById: () => null,
      escapeHtml: String,
      applyProfilePreviewGeometry() {},
      clearProfilePreviewGeometry() {},
      buildProfilePreviewGeometry: () => ({}),
      renderProfilePreviewCells: (rows) => JSON.stringify(rows),
      setBanner: (message, tone) => banners.push([message, tone]),
      captureAdminEditorOperation: () => ({ owns: () => true, advance() {} }),
      fetchJson: async (url) => {
        requests.push(url);
        throw new Error("no save in this test");
      },
      recordAdminEditorOutcome() {},
      describeMutationFailure: (action) => `${action} failed`,
    }
  );
  return { api, elements, banners, requests };
}

test("a fractional profile builder dimension shows a message instead of breaking the preview or Save", async () => {
  for (const values of [
    { rows: "1.5", columns: "1", slots: "1" },
    { rows: "1", columns: "1.5", slots: "1" },
    { rows: "2", columns: "2", slots: "2.5" },
  ]) {
    const { api, elements, banners, requests } = profileBuilderHarness(values);
    api.renderProfileBuilder();
    const label = JSON.stringify(values);
    assert.match(elements.profileBuilderPreviewSummary.textContent, /whole numbers/, label);
    assert.equal(elements.profileBuilderPreviewGrid.innerHTML, "[]", `${label} draws no partial layout`);

    await api.saveCustomProfile();
    assert.equal(requests.length, 0, `${label} is not sent`);
    assert.equal(banners.at(-1)[1], "error");
    assert.match(banners.at(-1)[0], /^Builder layout needs fixes before save: .*whole numbers/, label);
    assert.match(elements.profileBuilderResult.textContent, /whole numbers/, label);

    // The editor stays usable: a whole number renders the layout again.
    elements.profileBuilderRows.value = "2";
    elements.profileBuilderColumns.value = "1";
    elements.profileBuilderSlotCount.value = "2";
    api.renderProfileBuilder();
    assert.equal(elements.profileBuilderPreviewGrid.innerHTML, "[[1],[0]]", label);
    assert.doesNotMatch(elements.profileBuilderPreviewSummary.textContent, /whole numbers/, label);
  }
});

test("layout editor and storage-view previews use printed bay numbers without shifting internal slots", async () => {
  const oneBasedProfile = {
    id: "ubiquiti-unvr-pro-front-7",
    label: "UNVR Pro 7 Bay",
    rows: 2,
    columns: 4,
    slot_count: 7,
    slot_layout: [[0, 1, 2, null], [3, 4, 5, 6]],
    slot_number_base: 1,
    is_custom: false,
  };
  const zeroBasedProfile = {
    id: "generic-front-4",
    label: "Generic 4 Bay",
    rows: 1,
    columns: 4,
    slot_count: 4,
    slot_layout: [[0, 1, 2, 3]],
    slot_number_base: 0,
    is_custom: false,
  };
  const savedLegacyInherit = {
    id: "saved-inherit",
    label: "Saved Inherit",
    rows: 2,
    columns: 2,
    slot_count: 4,
    slot_layout: [[2, 3], [0, 1]],
    slot_number_base: null,
    is_custom: true,
  };
  const savedCustomOne = {
    id: "saved-one",
    label: "Saved One",
    rows: 1,
    columns: 4,
    slot_count: 4,
    slot_layout: [[0, 1, 2, 3]],
    slot_number_base: 1,
    is_custom: true,
  };
  const drawerBottom = {
    id: "dell-md1280-drawer-bottom-42",
    label: "MD1280 Bottom Drawer",
    rows: 1,
    columns: 4,
    slot_count: 4,
    slot_layout: [[42, 43, 44, 45]],
    slot_number_base: 1,
    is_custom: false,
  };
  const profiles = [oneBasedProfile, zeroBasedProfile, savedLegacyInherit, savedCustomOne, drawerBottom];
  const requests = [];
  const banners = [];
  const makeEl = (value = "", kind = "input", values = null) => {
    const listeners = new Map();
    const el = {
      value,
      checked: false,
      disabled: false,
      textContent: "",
      innerHTML: "",
      placeholder: "",
      title: "",
      dataset: { previousValue: value },
      style: {},
      options: values ? values.map((v) => ({ value: v, textContent: v })) : [],
      classList: { add() {}, remove() {}, toggle() {} },
      querySelectorAll: () => [],
      addEventListener(name, fn) {
        const list = listeners.get(name) || [];
        list.push(fn);
        listeners.set(name, list);
      },
      matches(selector) { return selector === "select" && kind === "select"; },
      closest() { return null; },
      dispatch(name, event = {}) {
        for (const fn of listeners.get(name) || []) fn({ target: el, ...event });
      },
    };
    return el;
  };
  const baseSelect = makeEl("0", "select", ["0", "1"]);
  const orderingSelect = makeEl("source-layout", "select", ["source-layout", "row-major-bottom", "custom-layout"]);
  const storageView = {
    id: "sv-unvr",
    label: "UNVR View",
    kind: "ses_enclosure",
    template_id: "ses-auto",
    profile_id: oneBasedProfile.id,
    order: 10,
    enabled: true,
    render: { show_in_main_ui: true, show_in_admin_ui: true, default_collapsed: false },
    binding: { mode: "auto", enclosure_ids: [], pool_names: [], serials: [], pcie_addresses: [], device_names: [] },
    layout_overrides: { slot_labels: { 0: "Left bay" }, slot_sizes: {} },
  };
  const elements = new Proxy({
    adminViewButtons: [], adminViewSwitches: [],
    profileCatalog: makeEl(),
    setupProfile: makeEl(oneBasedProfile.id, "select", profiles.map((p) => p.id)),
    profileBuilderPreviewSummary: makeEl(), profileBuilderPreviewGrid: makeEl(),
    profileBuilderPreviewMeta: makeEl(), profileBuilderPreviewBadge: makeEl(),
    profileBuilderDeleteButton: makeEl(), profileBuilderBadge: makeEl(),
    profileBuilderOrdering: orderingSelect, profileBuilderSlotNumberBase: baseSelect,
    profileBuilderLayoutEditor: makeEl(), profileBuilderLayoutText: makeEl(),
    profileBuilderResult: makeEl(), profileBuilderLabel: makeEl(""),
    profileBuilderId: makeEl(""), profileBuilderSummary: makeEl(""),
    profileBuilderRows: makeEl("1"), profileBuilderColumns: makeEl("1"),
    profileBuilderSlotCount: makeEl("1"),
    setupStorageViewSlotLabels: makeEl(""),
    setupStorageViewSlotLabelsNote: makeEl(""),
    setupStorageViewSlotSizes: makeEl(""),
    setupStorageViewLabel: makeEl(storageView.label),
    setupStorageViewId: makeEl(storageView.id),
    setupStorageViewTemplateSelect: makeEl("ses-auto", "select", ["ses-auto"]),
    setupStorageViewProfile: makeEl(oneBasedProfile.id, "select", profiles.map((p) => p.id)),
    setupStorageViewOrder: makeEl("10"),
    setupStorageViewEnabled: Object.assign(makeEl(), { checked: true }),
    setupStorageViewShowMain: Object.assign(makeEl(), { checked: true }),
    setupStorageViewCollapsed: makeEl(),
    setupStorageViewBindingMode: makeEl("auto", "select", ["auto"]),
    setupStorageViewEditor: makeEl(), setupStorageViewEmpty: makeEl(),
    setupStorageViewTemplateBadge: makeEl(),
    setupStorageViewPreviewSummary: makeEl(), setupStorageViewPreviewGrid: makeEl(),
    setupStorageViewPreviewMeta: makeEl(), setupStorageViewKindBadge: makeEl(),
  }, { get: (target, key) => target[key] ?? null });
  const state = {
    layoutSlotNumberBase: 1,
    profileBuilderSlotNumberBaseEdited: false,
    profiles,
    selectedProfileId: oneBasedProfile.id,
    loadedBuilderProfileId: "",
    profileBuilderGeneration: 0,
    profileBuilderRevision: 0,
    setupDirty: false,
    setupDraftRevision: 0,
    setupEditorGeneration: 1,
    storageViewTemplates: [{ id: "ses-auto", label: "SES Enclosure", kind: "ses_enclosure", default_slot_labels: {} }],
    storageViews: [storageView],
    selectedStorageViewId: storageView.id,
    storageViewSlotLabelProblems: {},
  };
  const api = loadFunctions(
    [
      namedConstant("BUILDER_ORDERING_LABELS"),
      ...namedFunctions(
        "builderOrderingLabel", "countSlots", "buildRectangularProfileLayout",
        "profileSlotNumberBase", "formatProfileSlotLabel", "setProfileBuilderSlotNumberBase",
        "serializeProfileLayoutText", "parseProfileLayoutText", "layoutsEqual",
        "detectGeneratedLayoutOrdering", "buildProfileRows", "currentBuilderOrdering",
        "resolveBuilderDraftLayout", "readProfileBuilderDraft", "builderDraftUsesSourceLayout",
        "resetProfileBuilder", "loadProfileIntoBuilder", "renderProfileBuilder",
        "profileReferenceCount", "describeProfileReferences", "lockActionsIfStopped",
        "saveCustomProfile", "normalizeProfilePreviewRows", "normalizeProfilePreviewRowGroups",
        "inferProfilePreviewDriveScale", "inferProfilePreviewLayoutMode",
        "buildProfilePreviewGeometry", "splitProfilePreviewRowIntoGroups",
        "profilePreviewBreakpoints", "profilePreviewFlatGroupedTemplate",
        "defaultProfilePreviewCell", "renderProfilePreviewCells",
        "getProfileById", "currentPinnedProfileId", "currentPinnedProfile", "previewProfile",
        "currentBuilderSourceProfile", "getStorageViewTemplate", "storageViewProfile",
        "buildStorageViewRows", "storageViewSlotLabel", "storageViewSlotNumberBase",
        "storageViewSlotSize", "orderedStorageViewSlotIndices",
        "isSatadomBootTemplate", "buildStorageViewPreviewCell", "storageViewEditorValues",
        "normalizeSlotLabelMap", "normalizeSlotSizeMap", "parseSlotLabelsText",
        "serializeSlotLabelsText", "describeUnknownSlotLabelBays",
        "parseSlotSizesText", "serializeSlotSizesText",
        "splitDelimitedLines", "syncStorageViewEditorFromState", "saveStorageViewEditorToState",
        "updateSelectedStorageView", "adoptGeneratedStorageViews", "normalizeStorageViews",
        "ensureStorageViewSelection", "getSelectedStorageView",
      ),
      bindEventsSource,
    ],
    [
      "bindEvents", "resetProfileBuilder", "loadProfileIntoBuilder", "renderProfileBuilder",
      "saveCustomProfile", "storageViewSlotLabel", "buildStorageViewPreviewCell",
      "syncStorageViewEditorFromState", "saveStorageViewEditorToState",
    ],
    {
      state, elements,
      document: { querySelectorAll: () => [] },
      window: { addEventListener() {}, location: { search: "" } },
      ALLOWED_M2_SIZES: new Set(["2230", "2242", "2260", "2280", "22110"]),
      suggestedCustomProfileId: (p) => `custom-${p.id}`,
      parseRowGroupsText: () => [], profileRowGroupsText: () => "",
      escapeHtml: String, applyProfilePreviewGeometry() {}, clearProfilePreviewGeometry() {},
      retireAdminEditorControls() {},
      setBanner: (message, tone) => banners.push({ message, tone }),
      captureAdminEditorOperation: () => ({ owns: () => true, advance() {} }),
      fetchJson: async (_url, opts) => {
        requests.push(JSON.parse(opts.body));
        throw new Error("stop after capturing payload");
      },
      recordAdminEditorOutcome() {}, describeMutationFailure: (a) => `${a} failed`,
      storageViewPreviewBindingValue: () => "",
      renderProfileOptions() {}, renderProfilePreview() {}, renderStorageViews() {},
      setupDraftSnapshot: () => "", recordSetupDraftChange() {},
      flushStorageViewRender() {}, uniqueStorageViewId: (v) => v, nextStorageViewOrder: () => 10,
      syncStorageViewFieldVisibility() {}, serializeDelimitedLines: (v) => (v || []).join("\n"),
      storageViewAddHelpText: () => "", liveEnclosureMatchesForProfile: () => [],
      currentSetupPlatform: () => "core", haTargetOptions: () => [],
      normalizeStorageView: (v) => v,
    }
  );
  api.bindEvents();

  // 1-based built-in shows printed bays 01..07; untouched copy omits slot_number_base.
  api.loadProfileIntoBuilder(oneBasedProfile);
  assert.equal(baseSelect.value, "1");
  assert.equal(elements.profileBuilderLayoutText.value, "01 02 03 --\n04 05 06 07");
  assert.match(elements.profileBuilderPreviewGrid.innerHTML, />01</);
  assert.match(elements.profileBuilderPreviewGrid.innerHTML, />07</);
  assert.doesNotMatch(elements.profileBuilderPreviewGrid.innerHTML, />00</);

  orderingSelect.value = "custom-layout";
  elements.profileBuilderLayoutText.value = "01 02 03 --\n04 05 06 07";
  await api.saveCustomProfile();
  assert.deepEqual(requests.at(-1).slot_layout, [[0, 1, 2, null], [3, 4, 5, 6]]);
  assert.equal("slot_number_base" in requests.at(-1), false);

  // Toggling base from 1 -> 0 through the shipped listener updates text/preview and sends explicit 0.
  baseSelect.value = "0";
  baseSelect.dispatch("change");
  assert.equal(elements.profileBuilderLayoutText.value, "00 01 02 --\n03 04 05 06");
  assert.match(elements.profileBuilderPreviewGrid.innerHTML, />00</);
  await api.saveCustomProfile();
  assert.deepEqual(requests.at(-1).slot_layout, [[0, 1, 2, null], [3, 4, 5, 6]]);
  assert.equal(requests.at(-1).slot_number_base, 0);

  // Inheriting layout under LAYOUT_SLOT_NUMBER_BASE=1 shows 01..04 and omits base on untouched save.
  state.selectedProfileId = savedLegacyInherit.id;
  elements.setupProfile.value = savedLegacyInherit.id;
  api.loadProfileIntoBuilder(savedLegacyInherit);
  assert.equal(baseSelect.value, "1");
  assert.equal(elements.profileBuilderLayoutText.value, "03 04\n01 02");
  elements.profileBuilderSummary.value = "Edited summary";
  await api.saveCustomProfile();
  assert.equal("slot_number_base" in requests.at(-1), false);
  assert.deepEqual(requests.at(-1).slot_layout, [[2, 3], [0, 1]]);

  // Explicitly choosing 0 on an inheriting layout sends 0.
  baseSelect.value = "0";
  baseSelect.dispatch("change");
  await api.saveCustomProfile();
  assert.equal(requests.at(-1).slot_number_base, 0);

  // Copy without Load (after reset and after loading a 0-based layout) keeps source layout base.
  api.resetProfileBuilder();
  state.selectedProfileId = oneBasedProfile.id;
  elements.setupProfile.value = oneBasedProfile.id;
  api.renderProfileBuilder();
  elements.profileBuilderId.value = "copy-unvr-reset";
  elements.profileBuilderLabel.value = "Copy UNVR Reset";
  elements.profileBuilderRows.value = "2";
  elements.profileBuilderColumns.value = "4";
  elements.profileBuilderSlotCount.value = "7";
  assert.equal(baseSelect.value, "1");
  await api.saveCustomProfile();
  assert.equal(requests.at(-1).source_profile_id, oneBasedProfile.id);
  assert.equal("slot_number_base" in requests.at(-1), false);

  state.selectedProfileId = zeroBasedProfile.id;
  elements.setupProfile.value = zeroBasedProfile.id;
  api.loadProfileIntoBuilder(zeroBasedProfile);
  assert.equal(baseSelect.value, "0");
  elements.profileCatalog.dispatch("click", {
    target: { closest: (sel) => sel === "[data-profile-id]" ? { dataset: { profileId: oneBasedProfile.id } } : null },
  });
  elements.profileBuilderId.value = "copy-unvr-click";
  elements.profileBuilderLabel.value = "Copy UNVR Click";
  assert.equal(baseSelect.value, "1");
  await api.saveCustomProfile();
  assert.equal(requests.at(-1).source_profile_id, oneBasedProfile.id);
  assert.equal("slot_number_base" in requests.at(-1), false);

  // Explicit saved 1 round-trips without sending an override when untouched.
  state.selectedProfileId = savedCustomOne.id;
  elements.setupProfile.value = savedCustomOne.id;
  api.loadProfileIntoBuilder(savedCustomOne);
  assert.equal(baseSelect.value, "1");
  assert.equal(elements.profileBuilderLayoutText.value, "01 02 03 04");
  orderingSelect.value = "custom-layout";
  await api.saveCustomProfile();
  assert.deepEqual(requests.at(-1).slot_layout, [[0, 1, 2, 3]]);
  assert.equal("slot_number_base" in requests.at(-1), false);

  // Typing past the last bay is refused and not silently shifted when changing First bay number.
  state.selectedProfileId = zeroBasedProfile.id;
  elements.setupProfile.value = zeroBasedProfile.id;
  api.loadProfileIntoBuilder(zeroBasedProfile);
  orderingSelect.value = "custom-layout";
  elements.profileBuilderLayoutText.value = "1 2 3 4";
  elements.profileBuilderLayoutText.dispatch("input");
  assert.match(elements.profileBuilderPreviewSummary.textContent, /\b4\b.*\b3\b/);
  const beforeRefused = requests.length;
  await api.saveCustomProfile();
  assert.equal(requests.length, beforeRefused);
  baseSelect.value = "1";
  baseSelect.dispatch("change");
  assert.equal(elements.profileBuilderLayoutText.value, "1 2 3 4");
  await api.saveCustomProfile();
  assert.deepEqual(requests.at(-1).slot_layout, [[0, 1, 2, 3]]);
  assert.equal(requests.at(-1).slot_number_base, 1);

  // Decision 1: Looking at another card while editing keeps the edited layout's base,
  // and changing ID to another existing layout or new copy converts typed numbers.
  const shiftedCustom = {
    id: "shifted-1-4",
    label: "Shifted 1-4",
    rows: 1,
    columns: 4,
    slot_count: 4,
    slot_layout: [[1, 2, 3, 4]],
    slot_number_base: 0,
    is_custom: true,
  };
  profiles.push(shiftedCustom);
  state.selectedProfileId = shiftedCustom.id;
  elements.setupProfile.value = shiftedCustom.id;
  api.loadProfileIntoBuilder(shiftedCustom);
  orderingSelect.value = "custom-layout";
  orderingSelect.dispatch("change");
  assert.equal(baseSelect.value, "0");
  assert.equal(elements.profileBuilderLayoutText.value, "01 02 03 04");
  elements.profileCatalog.dispatch("click", {
    target: { closest: (sel) => sel === "[data-profile-id]" ? { dataset: { profileId: oneBasedProfile.id } } : null },
  });
  elements.profileBuilderSummary.value = "Edited summary";
  await api.saveCustomProfile();
  assert.equal(baseSelect.value, "0");
  assert.deepEqual(requests.at(-1).slot_layout, [[1, 2, 3, 4]]);
  assert.equal("slot_number_base" in requests.at(-1), false);

  // Typing another existing custom ID converts typed numbers to that layout's base.
  state.selectedProfileId = zeroBasedProfile.id;
  elements.setupProfile.value = zeroBasedProfile.id;
  api.loadProfileIntoBuilder(zeroBasedProfile);
  orderingSelect.value = "custom-layout";
  orderingSelect.dispatch("change");
  assert.equal(baseSelect.value, "0");
  assert.equal(elements.profileBuilderLayoutText.value, "00 01 02 03");
  elements.profileBuilderId.value = savedCustomOne.id;
  elements.profileBuilderId.dispatch("input");
  assert.equal(baseSelect.value, "1");
  assert.equal(elements.profileBuilderLayoutText.value, "01 02 03 04");

  // New-ID copy follows the selected card and converts typed numbers.
  state.selectedProfileId = zeroBasedProfile.id;
  elements.setupProfile.value = zeroBasedProfile.id;
  api.loadProfileIntoBuilder(zeroBasedProfile);
  orderingSelect.value = "custom-layout";
  orderingSelect.dispatch("change");
  elements.profileBuilderId.value = "brand-new-copy";
  elements.profileBuilderId.dispatch("input");
  elements.profileCatalog.dispatch("click", {
    target: { closest: (sel) => sel === "[data-profile-id]" ? { dataset: { profileId: oneBasedProfile.id } } : null },
  });
  assert.equal(baseSelect.value, "1");
  assert.equal(elements.profileBuilderLayoutText.value, "01 02 03 04");

  // Offset drawer preserves its higher internal slot indices, can lose or gain bays,
  // and still refuses numbers past the adjusted limit.
  state.selectedProfileId = drawerBottom.id;
  elements.setupProfile.value = drawerBottom.id;
  api.loadProfileIntoBuilder(drawerBottom);
  orderingSelect.value = "custom-layout";
  elements.profileBuilderLayoutText.value = "43 44 45 46";
  elements.profileBuilderLayoutText.dispatch("input");
  await api.saveCustomProfile();
  assert.deepEqual(requests.at(-1).slot_layout, [[42, 43, 44, 45]]);
  elements.profileBuilderLayoutText.value = "43 44 45 47";
  elements.profileBuilderLayoutText.dispatch("input");
  assert.match(elements.profileBuilderPreviewSummary.textContent, /\b47\b.*\b46\b/);

  elements.profileBuilderLayoutText.value = "43 44 45 --";
  elements.profileBuilderSlotCount.value = "3";
  elements.profileBuilderSlotCount.dispatch("input");
  await api.saveCustomProfile();
  assert.deepEqual(requests.at(-1).slot_layout, [[42, 43, 44, null]]);

  elements.profileBuilderColumns.value = "5";
  elements.profileBuilderSlotCount.value = "5";
  elements.profileBuilderLayoutText.value = "43 44 45 46 47";
  elements.profileBuilderSlotCount.dispatch("input");
  await api.saveCustomProfile();
  assert.deepEqual(requests.at(-1).slot_layout, [[42, 43, 44, 45, 46]]);

  // Decision 4: Bay names keeps a nonexistent bay line and shows a message instead of dropping it.
  api.syncStorageViewEditorFromState();
  elements.setupStorageViewSlotLabels.value = "0=Old zero\n1=Left bay";
  elements.setupStorageViewSlotLabels.dispatch("change");
  api.syncStorageViewEditorFromState();
  assert.equal(elements.setupStorageViewSlotLabels.value, "0=Old zero\n1=Left bay");
  assert.match(elements.setupStorageViewSlotLabelsNote.textContent, /Bay 0 does not exist/);
  assert.deepEqual(JSON.parse(JSON.stringify(storageView.layout_overrides.slot_labels)), { 0: "Left bay" });
  elements.setupStorageViewSlotLabels.value = "1=Left bay";
  elements.setupStorageViewSlotLabels.dispatch("change");
  api.syncStorageViewEditorFromState();
  assert.equal(elements.setupStorageViewSlotLabelsNote.textContent, "");

  // Bay names box uses printed numbers and keeps saved names pointing at the same bay.
  api.syncStorageViewEditorFromState();
  assert.equal(elements.setupStorageViewSlotLabels.value, "1=Left bay");
  assert.match(elements.setupStorageViewSlotLabels.placeholder, /^1=/);
  elements.setupStorageViewSlotLabels.value = "1=Top left";
  elements.setupStorageViewSlotLabels.dispatch("change");
  assert.deepEqual(JSON.parse(JSON.stringify(storageView.layout_overrides.slot_labels)), { 0: "Top left" });
  assert.equal(api.storageViewSlotLabel(storageView, 0), "Top left");
  assert.equal(api.storageViewSlotLabel(storageView, 1), "02");

  // Decision 3: M.2 sizes uses the same 1-based printed numbers as Bay names.
  const m2View = {
    id: "sv-m2",
    label: "M2 View",
    kind: "nvme_carrier",
    template_id: "m2-2",
    profile_id: "",
    order: 20,
    enabled: true,
    render: { show_in_main_ui: true, show_in_admin_ui: true, default_collapsed: false },
    binding: { mode: "auto", enclosure_ids: [], pool_names: [], serials: [], pcie_addresses: [], device_names: [] },
    layout_overrides: { slot_labels: { 0: "First" }, slot_sizes: { 0: "2230" } },
  };
  state.storageViewTemplates.push({
    id: "m2-2", label: "2x M.2", kind: "nvme_carrier", rows: 1, columns: 2, slot_count: 2, slot_layout: [[0, 1]],
    default_slot_labels: { 0: "M2-1", 1: "M2-2" },
  });
  state.storageViews.push(m2View);
  state.selectedStorageViewId = m2View.id;
  api.syncStorageViewEditorFromState();
  assert.equal(elements.setupStorageViewSlotLabels.value, "1=First");
  assert.equal(elements.setupStorageViewSlotSizes.value, "1=2230");
  elements.setupStorageViewSlotSizes.value = "1=2230\n2=22110";
  elements.setupStorageViewSlotSizes.dispatch("change");
  assert.deepEqual(JSON.parse(JSON.stringify(m2View.layout_overrides.slot_sizes)), { 0: "2230", 1: "22110" });
  state.selectedStorageViewId = storageView.id;

  // Changing the view's profile from 1-based to 0-based keeps slot 0 mapped to "Top left".
  api.syncStorageViewEditorFromState();
  elements.setupStorageViewProfile.value = zeroBasedProfile.id;
  elements.setupStorageViewProfile.dispatch("change");
  assert.deepEqual(JSON.parse(JSON.stringify(storageView.layout_overrides.slot_labels)), { 0: "Top left" });
  api.syncStorageViewEditorFromState();
  assert.equal(elements.setupStorageViewSlotLabels.value, "0=Top left");

  // Inheriting ses_enclosure view honors site-wide layoutSlotNumberBase = 1.
  storageView.profile_id = savedLegacyInherit.id;
  storageView.layout_overrides = null;
  assert.equal(api.storageViewSlotLabel(storageView, 0), "01");
  storageView.profile_id = oneBasedProfile.id;
  assert.doesNotMatch(api.buildStorageViewPreviewCell({ kind: "ses_enclosure", profile_id: oneBasedProfile.id }, 0), /slot 0/);
  assert.doesNotMatch(api.buildStorageViewPreviewCell({ kind: "manual" }, 0), /slot 0/);
  assert.doesNotMatch(api.buildStorageViewPreviewCell({ kind: "boot_devices", template_id: "boot-2" }, 0), /slot 0/);
  assert.doesNotMatch(api.buildStorageViewPreviewCell({ kind: "boot_devices", template_id: "satadom-pair-2" }, 0), /slot 0/);
  assert.match(api.buildStorageViewPreviewCell({ kind: "nvme_carrier" }, 0), /2280/);
});

function storageViewMoveHarness(storageViews, selectedStorageViewId) {
  const state = { storageViews, selectedStorageViewId, storageViewTemplates: [], setupDirty: false, setupDraftRevision: 0 };
  const api = loadFunctions(
    [
      sourceBetween("  function normalizeStorageView(", "\n  function createStorageViewFromTemplate"),
      sourceBetween("  function adoptGeneratedStorageViews(", "\n  function updateSelectedStorageView"),
      ...namedFunctions("moveSelectedStorageView"),
    ],
    ["moveSelectedStorageView", "normalizeStorageViews"],
    {
      state,
      getSelectedStorageView: () => state.storageViews.find((view) => view.id === state.selectedStorageViewId) || null,
      getStorageViewTemplate: () => null,
      normalizeSlotLabelMap: () => ({}),
      normalizeSlotSizeMap: () => ({}),
      slugify: (value) => String(value),
      renderStorageViews() {},
    }
  );
  return { api, state };
}

function savedView(id, order) {
  return { id, label: id, kind: "ses_enclosure", template_id: "ses-auto", order };
}

test("Move Up and Move Down reorder saved views that share an order value", () => {
  const { api, state } = storageViewMoveHarness(
    [savedView("view-a", 10), savedView("view-b", 10), savedView("view-c", 10)],
    "view-a"
  );
  state.storageViews = api.normalizeStorageViews(state.storageViews);
  const ids = () => state.storageViews.map((view) => view.id).join(",");
  const reloaded = () => api.normalizeStorageViews(JSON.parse(JSON.stringify(state.storageViews)))
    .map((view) => view.id).join(",");

  api.moveSelectedStorageView(1);
  assert.equal(ids(), "view-b,view-a,view-c");
  assert.equal(reloaded(), "view-b,view-a,view-c", "the saved order values keep the move");
  assert.equal(state.setupDirty, true);
  assert.equal(state.selectedStorageViewId, "view-a");

  api.moveSelectedStorageView(1);
  assert.equal(ids(), "view-b,view-c,view-a");
  state.selectedStorageViewId = "view-c";
  api.moveSelectedStorageView(-1);
  assert.equal(ids(), "view-c,view-b,view-a");
  assert.equal(reloaded(), "view-c,view-b,view-a");
  assert.equal(new Set(state.storageViews.map((view) => view.order)).size, 3, "every view has its own order value");

  // The first view cannot move up.
  api.moveSelectedStorageView(-1);
  assert.equal(ids(), "view-c,view-b,view-a");
});

test("moving views with distinct order values still swaps only those two values", () => {
  const { api, state } = storageViewMoveHarness(
    [savedView("view-a", 10), savedView("view-b", 25), savedView("view-c", 40)],
    "view-b"
  );
  state.storageViews = api.normalizeStorageViews(state.storageViews);
  api.moveSelectedStorageView(1);
  assert.equal(
    JSON.stringify(state.storageViews.map((view) => [view.id, view.order])),
    JSON.stringify([["view-a", 10], ["view-c", 25], ["view-b", 40]])
  );
});
