"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const SCRIPT_PATH = path.resolve(__dirname, "../../admin_service/static/admin.js");
const STYLE_PATH = path.resolve(__dirname, "../../admin_service/static/admin.css");
const TEMPLATE_PATH = path.resolve(__dirname, "../../admin_service/templates/base.html");
const SOURCE = fs.readFileSync(SCRIPT_PATH, "utf8");
const STYLES = fs.readFileSync(STYLE_PATH, "utf8");
const TEMPLATE = fs.readFileSync(TEMPLATE_PATH, "utf8");

function sourceBetween(startMarker, endMarker) {
  const start = SOURCE.indexOf(startMarker);
  assert.notEqual(start, -1, `missing start marker: ${startMarker}`);
  const end = SOURCE.indexOf(endMarker, start);
  assert.notEqual(end, -1, `missing end marker: ${endMarker}`);
  return SOURCE.slice(start, end);
}

function loadFunctions(snippets, names, bindings = {}) {
  const context = vm.createContext({ console, ...bindings });
  vm.runInContext(
    `${snippets.join("\n")}\nglobalThis.__tested = { ${names.join(", ")} };`,
    context,
    { filename: "admin.js" }
  );
  return context.__tested;
}

function sparseElements(values = {}) {
  return new Proxy(values, { get: (target, property) => target[property] ?? null });
}

const collectSetupSource = sourceBetween(
  "  function collectSetupPayload",
  "\n  async function discoverQuantastorHaNodes"
);

function collectSetupPayload({ sshUser = "", bmcEnabled = false, bmcHost = "" } = {}) {
  const elements = sparseElements({
    setupPlatform: { value: "core" },
    setupSshEnabled: { checked: true },
    setupSshHost: { value: "host.example.test" },
    setupSshKeyMode: { value: "none" },
    setupSshUser: { value: sshUser },
    setupSystemId: { value: "system-a" },
    setupTruenasHost: { value: "https://api.example.test" },
    setupSshPort: { value: "22" },
    setupSshStrictHostKey: { checked: true },
    setupBmcEnabled: { checked: bmcEnabled },
    setupBmcHost: { value: bmcHost },
    setupBmcVerifySsl: { checked: true },
    setupBmcTimeoutSeconds: { value: "15" },
  });
  const state = { loadedSystemId: null, storageViews: [] };
  const { collectSetupPayload: collect } = loadFunctions(
    [collectSetupSource],
    ["collectSetupPayload"],
    {
      draftViewOrder: () => [],
      collectSecretField: () => null,
      collectSshCommandUpdate: () => ({
        ssh_commands: [],
        ssh_commands_action: "default",
        ssh_commands_source_system_id: null,
      }),
      collectTlsServerName: () => null,
      currentQuantastorHaNodes: () => [],
      currentSetupPlatform: () => "core",
      elements,
      getSystemById: () => null,
      isEditingLoadedSystem: () => false,
      normalizeConnectionHost: (value) => String(value || "").trim(),
      normalizeKeyMode: (value) => value,
      platformSupportsSavedSudo: () => true,
      recommendedSshUserForPlatform: () => "jbodmap",
      setupPlatformUsesBmcOnlyHost: () => false,
      setupPlatformUsesSshOnlyHost: () => false,
      state,
    }
  );
  return collect();
}

test("cleared SSH user remains intentionally blank in the setup payload", () => {
  const payload = collectSetupPayload({ sshUser: "" });
  assert.equal(payload.ssh_user, null);
});

test("setup payload does not expose a caller-controlled known-hosts path", () => {
  const payload = collectSetupPayload();

  assert.equal(Object.hasOwn(payload, "ssh_known_hosts_path"), false);
});

test("bootstrap rejects a deliberately blank service user", () => {
  const collectBootstrapSource = sourceBetween(
    "  function collectBootstrapPayload()",
    "\n  function collectEsxiHostPrepInstallPayload"
  );
  const elements = sparseElements({
    setupBootstrapHost: { value: "host.example.test" },
    setupBootstrapUser: { value: "root" },
    setupBootstrapInstallSudo: { checked: true },
  });
  const { collectBootstrapPayload } = loadFunctions(
    [collectBootstrapSource],
    ["collectBootstrapPayload"],
    {
      bootstrapEnabledForSession: () => true,
      collectBootstrapSudoCommands: () => [],
      collectSetupPayload: () => ({
        platform: "core",
        ssh_enabled: true,
        ssh_host: "host.example.test",
        ssh_port: 22,
        ssh_user: null,
        ssh_strict_host_key_checking: true,
      }),
      elements,
      normalizeConnectionHost: (value) => String(value || "").trim(),
      platformSupportsBootstrap: () => true,
      resolveBootstrapServiceKey: () => ({
        service_key_name: "id_truenas",
        service_key_path: null,
        service_public_key: null,
      }),
      suggestedConnectionHost: () => "host.example.test",
    }
  );

  assert.throws(() => collectBootstrapPayload(), /SSH user.*required/i);
});

test("disabled BMC access does not persist a stale host", () => {
  const payload = collectSetupPayload({ bmcEnabled: false, bmcHost: "https://api.example.test" });
  assert.equal(payload.bmc_host, null);
});

test("enabling BMC access does not copy the API host into an empty field", () => {
  const syncBmcSource = sourceBetween(
    "  function syncBmcFields()",
    "\n  function maybeLoadRecommendedCommands"
  );
  const elements = sparseElements({
    setupBmcEnabled: { checked: true, disabled: false },
    setupBmcHost: { value: "" },
    setupBmcHelp: { textContent: "" },
  });
  const { syncBmcFields } = loadFunctions([syncBmcSource], ["syncBmcFields"], {
    currentSetupPlatform: () => "core",
    document: { querySelectorAll: () => [] },
    elements,
    suggestedConnectionHost: () => "https://api.example.test",
  });

  syncBmcFields();

  assert.equal(elements.setupBmcHost.value, "");
});

test("manual SSH-user edits suppress automatic recommendation reloads", () => {
  const maybeLoadSource = sourceBetween(
    "  function maybeLoadRecommendedSshUser",
    "\n  function collectSetupCommands"
  );
  const elements = sparseElements({
    setupPlatform: { value: "core" },
    setupSshUser: { value: "" },
  });
  const state = { sshUserAutoPlatform: null, sshUserEdited: true };
  let recommendationLoads = 0;
  const { maybeLoadRecommendedSshUser } = loadFunctions(
    [maybeLoadSource],
    ["maybeLoadRecommendedSshUser"],
    {
      elements,
      recommendedSshUserForPlatform: () => "jbodmap",
      setRecommendedSshUser: () => {
        recommendationLoads += 1;
        elements.setupSshUser.value = "jbodmap";
      },
      state,
    }
  );

  maybeLoadRecommendedSshUser();

  assert.equal(recommendationLoads, 0);
  assert.equal(elements.setupSshUser.value, "");
});

test("profile catalog cards are native pressed buttons", () => {
  const renderSource = sourceBetween(
    "  function renderProfileCatalog()",
    "\n  function getStorageViewTemplate"
  );
  const elements = sparseElements({
    profileCatalog: { innerHTML: "" },
    profileCatalogCount: { textContent: "" },
  });
  const profile = {
    id: "profile-a",
    label: "Profile A",
    summary: "Synthetic profile.",
    rows: 1,
    columns: 1,
    slot_count: 1,
    source: "built-in",
    reference_count: 0,
  };
  const state = { profiles: [profile] };
  const { renderProfileCatalog } = loadFunctions([renderSource], ["renderProfileCatalog"], {
    elements,
    escapeHtml: (value) => String(value),
    previewProfile: () => profile,
    state,
  });

  renderProfileCatalog();

  assert.match(elements.profileCatalog.innerHTML, /<button\b/);
  assert.match(elements.profileCatalog.innerHTML, /type="button"/);
  assert.match(elements.profileCatalog.innerHTML, /aria-pressed="true"/);
  assert.doesNotMatch(elements.profileCatalog.innerHTML, /<article\b/);
});

test("admin stylesheet has one hidden utility and visible keyboard focus", () => {
  assert.equal((STYLES.match(/\.hidden\s*\{/g) || []).length, 1);
  assert.match(STYLES, /:focus-visible/);
  assert.match(STYLES, /\.profile-card:focus-visible/);
  assert.doesNotMatch(STYLES, /\.runtime-card-status\.is-running/);
  assert.doesNotMatch(STYLES, /\.runtime-card-status\.is-stopped/);
});

test("admin page links to the project logo in its own static directory", () => {
  assert.ok(TEMPLATE.includes(`<link rel="icon" type="image/svg+xml" href="{{ url_for('static', path='logo.svg') }}">`));
  assert.deepEqual(fs.readFileSync(path.resolve(__dirname, "../../admin_service/static/logo.svg")),
    fs.readFileSync(path.resolve(__dirname, "../../docs/images/logo.svg")));
});

test("countdown ticks reuse the existing release-note link", () => {
  const updateSource = sourceBetween(
    "  function updateAdminMeta()",
    "\n  function normalizeAdminView"
  );
  const releaseNote = {
    className: "",
    children: [],
    get firstElementChild() {
      return this.children[0] || null;
    },
    set textContent(value) {
      this.text = value;
      this.children = [];
    },
    replaceChildren(...children) {
      this.children = children;
    },
  };
  const elements = sparseElements({ releaseNote });
  const state = {
    releaseStatus: {
      latest_url: "https://example.test/releases/v1",
      status: "current",
      summary: "Current release",
    },
  };
  const document = {
    createElement: (tagName) => ({ tagName: tagName.toUpperCase() }),
  };
  const { updateAdminMeta } = loadFunctions([updateSource], ["updateAdminMeta"], {
    document,
    elements,
    formatCountdown: () => "1m 00s",
    formatLocalTimestamp: (value) => String(value),
    safeHttpUrl: (value) => value,
    syncSessionBanner: () => {},
    state,
    URL,
    window: { location: { href: "http://127.0.0.1:8082/" } },
  });

  updateAdminMeta();
  const firstLink = releaseNote.firstElementChild;
  updateAdminMeta();

  assert.ok(firstLink);
  assert.equal(releaseNote.firstElementChild, firstLink);
});

test("missing admin expiry renders Stays running", () => {
  const formatSource = sourceBetween(
    "  const SESSION_WARNING_MS",
    "\n  function describeAutoStopDuration"
  );
  const { formatCountdown } = loadFunctions([formatSource], ["formatCountdown"], {
    state: { admin: { expires_at: null } },
  });

  assert.equal(formatCountdown(), "Stays running");
});

test("SSH and bootstrap host follow load, enable, edit, and submit sequences", () => {
  const bmcOnlySource = sourceBetween("  function setupPlatformUsesBmcOnlyHost(", "\n  function platformRequirements");
  const tlsBundleSource = sourceBetween("  function suggestedTlsBundleName()", "\n  function formatTlsValidityDate");
  const syncBmcSource = sourceBetween("  function syncBmcFields()", "\n  function maybeLoadRecommendedCommands");
  const connectionHostSource = sourceBetween("  function normalizeConnectionHost(", "\n  function collectTlsServerName");
  const syncSshSource = sourceBetween("  function syncSshFields()", "\n  function bootstrapEnabledForSession");
  const resetSetupSource = sourceBetween("  function resetSetupForm()", "\n  function loadSystemIntoForm");
  const loadSystemSource = sourceBetween("  function loadSystemIntoForm(system)", "\n  function collectSetupPayload");
  const collectBootstrapSource = sourceBetween("  function collectBootstrapPayload()", "\n  function collectEsxiHostPrepInstallPayload");
  const listenerSource = sourceBetween("    elements.setupTruenasHost?.addEventListener(\"change\", ", "\n    [elements.setupSystemLabel");

  const makeField = (value = "") => {
    const handlers = {};
    return {
      value,
      addEventListener(type, fn) { (handlers[type] ||= []).push(fn); },
      dispatch(type) { (handlers[type] || []).forEach((fn) => fn()); },
    };
  };
  const makeWarning = () => {
    const classes = new Set(["hidden"]);
    return {
      textContent: "",
      classList: {
        toggle(name, force) {
          if (force) classes.add(name);
          else classes.delete(name);
        },
        contains(name) { return classes.has(name); },
      },
    };
  };

  function buildHarness() {
    const state = { loadedSystemId: null, storageViews: [], tlsInspection: null, systems: [] };
    const elements = sparseElements({
      setupSystemId: { value: "" },
      setupSystemLabel: { value: "" },
      setupPlatform: { value: "core" },
      setupTruenasHost: makeField(""),
      setupBmcEnabled: { checked: false, disabled: false },
      setupBmcHost: makeField(""),
      setupBmcHelp: { textContent: "" },
      setupSshEnabled: { checked: false },
      setupSshHost: makeField(""),
      setupSshHostBmcWarning: makeWarning(),
      setupSshUser: { value: "jbodmap" },
      setupSshPort: { value: "22" },
      setupSshKeyMode: { value: "reuse" },
      setupSshStrictHostKey: { checked: true },
      setupGenerateKeyName: { value: "" },
      setupTlsInspectionResult: { textContent: "" },
      setupBootstrapEnabled: { checked: false },
      setupBootstrapHost: makeField(""),
      setupBootstrapUser: { value: "root" },
      setupBootstrapInstallSudo: { checked: true },
      setupBootstrapAllowWrites: { checked: false },
    });
    const currentSetupPlatform = () => elements.setupPlatform.value;
    const noop = () => {};
    const tested = loadFunctions(
      [
        "let sshFieldNodes = null; let sshBodyNodes = null;",
        bmcOnlySource,
        tlsBundleSource,
        syncBmcSource,
        connectionHostSource,
        syncSshSource,
        resetSetupSource,
        loadSystemSource,
        collectSetupSource,
        collectBootstrapSource,
        listenerSource,
      ],
      [
        "resetSetupForm",
        "loadSystemIntoForm",
        "syncBmcFields",
        "syncSshFields",
        "collectSetupPayload",
        "collectBootstrapPayload",
        "suggestedTlsBundleName",
      ],
      {
        BMC_ONLY_BOOTSTRAP_NOTE: "bmc only",
        bootstrapEnabledForSession: () => Boolean(elements.setupSshEnabled.checked && elements.setupBootstrapEnabled.checked),
        collectBootstrapSudoCommandPayload: () => ({ sudo_commands: [], ssh_commands_source_system_id: null }),
        clearFieldError: () => {}, setupValues: () => "",
        collectSecretField: () => null,
        collectSshCommandUpdate: () => ({ ssh_commands: [], ssh_commands_action: "default", ssh_commands_source_system_id: null }),
        collectTlsServerName: () => null,
        currentQuantastorHaNodes: () => [],
        currentSetupPlatform,
        document: { querySelectorAll: () => [] },
        elements,
        getSystemById: (id) => state.systems.find((item) => item.id === id) || null,
        isEditingLoadedSystem: () => Boolean(state.loadedSystemId && elements.setupSystemId.value === state.loadedSystemId),
        window: { AdminProxmox: { completeAddress: noop } },
        loadSetupSshKey: noop,
        loadSshCommandState: noop,
        maybeLoadRecommendedSshUser: () => {
          if (!elements.setupSshUser.value.trim()) elements.setupSshUser.value = "jbodmap";
        },
        normalizeHaNodes: (nodes) => nodes,
        normalizeKeyMode: (value) => value || "reuse",
        normalizeKeyName: (value) => String(value || "").trim(),
        platformSupportsBootstrap: (p = currentSetupPlatform()) => !["esxi", "ipmi", "proxmox"].includes(String(p || "").toLowerCase()),
        platformSupportsSavedSudo: () => true,
        recommendedSshUserForPlatform: () => "jbodmap",
        refreshSavedTlsTrustStatus: noop,
        renderExistingSystems: noop,
        renderProfileCatalog: noop,
        renderProfileOptions: noop,
        renderProfilePreview: noop,
        renderQuantastorHaSection: noop,
        renderStorageViews: noop,
        renderTlsInspection: noop,
        renderTlsServerNameSuggestions: noop,
        replaceStorageViewState: (views) => { state.storageViews = views; },
        resetLiveEnclosureState: noop,
        resetStorageViewCandidateState: noop,
        resolveBootstrapServiceKey: () => ({ service_key_name: "id_test", service_key_path: null, service_public_key: null }),
        retireAdminEditorControls: noop,
        redactSecretFields: noop,
        offerKeyName: noop,
        clearTlsInspection: noop,
        draftViewOrder: () => [],
        scheduleSudoersPreviewRefresh: noop,
        setRecommendedCommands: noop,
        state,
        suggestedKeyName: () => "id_test",
        syncApiSecretReentry: noop,
        syncBootstrapFields: noop,
        syncEsxiHostPrepFields: noop,
        syncKeyHelp: noop,
        syncKeyMode: noop,
        syncPlatformHelp: noop,
        syncPlatformSpecificSetupFields: noop,
        syncTlsServerNameHelp: noop,
        syncTlsTrustStatus: noop,
        syncVerifySslHelp: noop,
        updateCreateButton: noop,
        fetchLiveEnclosures: noop,
        fetchStorageViewCandidates: noop,
      }
    );
    return { ...tested, elements, state };
  }

  // Fresh CORE form: enable SSH -> edit SSH host -> bootstrap host follows without manual clearing.
  const fresh = buildHarness();
  fresh.resetSetupForm();
  fresh.elements.setupTruenasHost.value = "https://nas.example.test";
  fresh.elements.setupTruenasHost.dispatch("change");
  assert.equal(fresh.elements.setupSshHost.value, "");
  assert.equal(fresh.elements.setupBootstrapHost.value, "");
  fresh.elements.setupBmcEnabled.checked = true;
  fresh.elements.setupBmcHost.value = "bmc.example.test";
  fresh.syncBmcFields();
  fresh.elements.setupSshEnabled.checked = true;
  fresh.elements.setupBootstrapEnabled.checked = true;
  fresh.syncSshFields();
  assert.equal(fresh.elements.setupSshHost.value, "nas.example.test");
  assert.equal(fresh.elements.setupBootstrapHost.value, "nas.example.test");
  fresh.elements.setupSshHost.value = "ssh.example.test";
  fresh.elements.setupSshHost.dispatch("input");
  fresh.elements.setupSshHost.dispatch("change");
  assert.equal(fresh.elements.setupBootstrapHost.value, "ssh.example.test");
  assert.equal(fresh.collectBootstrapPayload().host, "ssh.example.test");

  // Typed bootstrap host is kept even when it equals the BMC address.
  fresh.elements.setupBootstrapHost.value = "bmc.example.test";
  fresh.elements.setupBootstrapHost.dispatch("input");
  fresh.elements.setupSshHost.value = "other-ssh.example.test";
  fresh.elements.setupSshHost.dispatch("change");
  fresh.elements.setupBmcHost.value = "bmc-2.example.test";
  fresh.syncBmcFields();
  fresh.syncSshFields();
  assert.equal(fresh.elements.setupBootstrapHost.value, "bmc.example.test");
  assert.equal(fresh.collectBootstrapPayload().host, "bmc.example.test");

  // Load saved CORE system with distinct API, SSH, and BMC hosts.
  const h = buildHarness();
  h.loadSystemIntoForm({
    id: "core-distinct", label: "Core", platform: "core",
    truenas_host: "https://nas.example.test", bmc_enabled: true, bmc_host: "bmc.example.test",
    ssh_enabled: true, ssh_host: "ssh.example.test", ssh_user: "jbodmap",
  });
  h.elements.setupBootstrapEnabled.checked = true;
  assert.equal(h.elements.setupSshHost.value, "ssh.example.test");
  assert.equal(h.elements.setupBootstrapHost.value, "ssh.example.test");
  assert.equal(h.collectBootstrapPayload().host, "ssh.example.test");
  assert.equal(h.elements.setupSshHostBmcWarning.classList.contains("hidden"), true);

  // Load saved IPMI system with blank SSH host, then enable SSH: both stay blank.
  h.loadSystemIntoForm({
    id: "ipmi-blank", label: "BMC", platform: "ipmi",
    truenas_host: "bmc.example.test", bmc_enabled: true, bmc_host: "bmc.example.test",
    ssh_enabled: false, ssh_host: "",
  });
  h.elements.setupSshEnabled.checked = true;
  h.syncSshFields();
  assert.equal(h.elements.setupSshHost.value, "");
  assert.equal(h.elements.setupBootstrapHost.value, "");
  assert.equal(h.collectSetupPayload().ssh_host, null);

  // Load legacy system saved with BMC as SSH host in another normal form: keep value and show warning.
  h.loadSystemIntoForm({
    id: "legacy-bmc", label: "Legacy", platform: "core",
    truenas_host: "https://nas.example.test", bmc_enabled: true, bmc_host: "bmc.example.test",
    ssh_enabled: true, ssh_host: "https://BMC.example.test.:443/", ssh_user: "jbodmap",
  });
  assert.equal(h.elements.setupSshHost.value, "https://BMC.example.test.:443/");
  assert.equal(h.elements.setupSshHostBmcWarning.classList.contains("hidden"), false);
  assert.equal(h.elements.setupSshHostBmcWarning.textContent, "This is also the BMC's address.");
  // Notice stays visible when BMC access is unticked while a BMC host remains in the form.
  h.elements.setupBmcEnabled.checked = false;
  h.syncBmcFields();
  assert.equal(h.elements.setupSshHostBmcWarning.classList.contains("hidden"), false);
  assert.equal(h.elements.setupSshHostBmcWarning.textContent, "This is also the BMC's address.");
  h.elements.setupBmcHost.value = "";
  h.syncBmcFields();
  assert.equal(h.elements.setupSshHostBmcWarning.classList.contains("hidden"), true);
  h.elements.setupBmcHost.value = "bmc.example.test";
  h.syncBmcFields();
  assert.equal(h.elements.setupSshHostBmcWarning.classList.contains("hidden"), false);
  h.elements.setupSshHost.value = "host.example.test";
  h.elements.setupSshHost.dispatch("input");
  assert.equal(h.elements.setupSshHostBmcWarning.classList.contains("hidden"), true);
  assert.equal(h.elements.setupBootstrapHost.value, "host.example.test");

  // Uppercase auto-filled host still follows SSH host edits after bootstrap lowercases it.
  const upper = buildHarness();
  upper.resetSetupForm();
  upper.elements.setupTruenasHost.value = "NAS.example.test";
  upper.elements.setupSshEnabled.checked = true;
  upper.elements.setupBootstrapEnabled.checked = true;
  upper.syncSshFields();
  assert.equal(upper.elements.setupBootstrapHost.value, "NAS.example.test");
  upper.elements.setupBootstrapHost.value = "nas.example.test";
  upper.elements.setupSshHost.value = "ssh2.example.test";
  upper.elements.setupSshHost.dispatch("input");
  upper.elements.setupSshHost.dispatch("change");
  assert.equal(upper.elements.setupBootstrapHost.value, "ssh2.example.test");

  // Normal-form matching (trailing dot, scheme, case, port) prevents BMC prefill on other platforms.
  for (const primary of ["https://bmc.example.test./", "HTTPS://BMC.EXAMPLE.TEST:8443/", "ssh://bmc.example.test:22"]) {
    const same = buildHarness();
    same.resetSetupForm();
    same.elements.setupPlatform.value = "core";
    same.elements.setupTruenasHost.value = primary;
    same.elements.setupBmcEnabled.checked = true;
    same.elements.setupBmcHost.value = "bmc.example.test";
    same.elements.setupSshEnabled.checked = true;
    same.elements.setupBootstrapEnabled.checked = true;
    same.syncBmcFields();
    same.syncSshFields();
    assert.equal(same.elements.setupSshHost.value, "", primary);
    assert.equal(same.elements.setupBootstrapHost.value, "", primary);
    assert.throws(() => same.collectBootstrapPayload(), /Enter an SSH host/i);
  }

  // TLS bundle name fallback uses the primary host, or BMC only on IPMI, before trusted-remote.
  const tls = buildHarness();
  tls.elements.setupTruenasHost.value = "https://nas.example.test";
  tls.elements.setupBmcEnabled.checked = true;
  tls.elements.setupBmcHost.value = "bmc.example.test";
  assert.equal(tls.suggestedTlsBundleName(), "nas.example.test");

  const tlsIpmiNew = buildHarness();
  tlsIpmiNew.elements.setupPlatform.value = "ipmi";
  tlsIpmiNew.elements.setupBmcHost.value = "bmc.example.test";
  assert.equal(tlsIpmiNew.suggestedTlsBundleName(), "bmc.example.test");

  const tlsIpmiLoaded = buildHarness();
  tlsIpmiLoaded.elements.setupPlatform.value = "ipmi";
  tlsIpmiLoaded.elements.setupTruenasHost.value = "bmc.example.test";
  tlsIpmiLoaded.elements.setupBmcHost.value = "bmc.example.test";
  assert.equal(tlsIpmiLoaded.suggestedTlsBundleName(), "bmc.example.test");

  const tlsCoreShared = buildHarness();
  tlsCoreShared.elements.setupPlatform.value = "core";
  tlsCoreShared.elements.setupTruenasHost.value = "https://shared.example.test";
  tlsCoreShared.elements.setupBmcHost.value = "shared.example.test";
  assert.equal(tlsCoreShared.suggestedTlsBundleName(), "shared.example.test");

  const tlsCoreEmpty = buildHarness();
  tlsCoreEmpty.elements.setupPlatform.value = "core";
  tlsCoreEmpty.elements.setupBmcHost.value = "bmc.example.test";
  assert.equal(tlsCoreEmpty.suggestedTlsBundleName(), "trusted-remote");
});
