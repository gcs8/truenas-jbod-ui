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

test("SSH and bootstrap host suggestions default to saved SSH host or primary host, never BMC", () => {
  const bmcOnlySource = sourceBetween("  function setupPlatformUsesBmcOnlyHost(", "\n  function platformRequirements");
  const tlsBundleSource = sourceBetween("  function suggestedTlsBundleName()", "\n  function formatTlsValidityDate");
  const syncBmcSource = sourceBetween("  function syncBmcFields()", "\n  function maybeLoadRecommendedCommands");
  const connectionHostSource = sourceBetween("  function normalizeConnectionHost(", "\n  function collectTlsServerName");
  const syncSshSource = sourceBetween("  function syncSshFields()", "\n  function bootstrapEnabledForSession");
  const collectBootstrapSource = sourceBetween("  function collectBootstrapPayload()", "\n  function collectEsxiHostPrepInstallPayload");

  function buildHarness(init = {}) {
    const elements = sparseElements({
      setupSystemId: { value: init.systemId || "" },
      setupSystemLabel: { value: init.systemLabel || "" },
      setupPlatform: { value: init.platform || "core" },
      setupTruenasHost: { value: init.truenasHost || "" },
      setupBmcEnabled: { checked: Boolean(init.bmcHost), disabled: false },
      setupBmcHost: { value: init.bmcHost || "" },
      setupBmcHelp: { textContent: "" },
      setupSshEnabled: { checked: Boolean(init.sshEnabled) },
      setupSshHost: { value: init.sshHost || "" },
      setupBootstrapEnabled: { checked: true },
      setupBootstrapHost: { value: init.bootstrapHost || "" },
      setupBootstrapUser: { value: "root" },
      setupBootstrapInstallSudo: { checked: true },
      setupBootstrapAllowWrites: { checked: false },
    });
    const currentSetupPlatform = () => elements.setupPlatform.value;
    const tested = loadFunctions(
      ["let sshFieldNodes = null; let sshBodyNodes = null;", bmcOnlySource, tlsBundleSource, syncBmcSource, connectionHostSource, syncSshSource, collectBootstrapSource],
      ["suggestedConnectionHost", "suggestedTlsBundleName", "syncBmcFields", "syncSshFields", "collectBootstrapPayload"],
      {
        BMC_ONLY_BOOTSTRAP_NOTE: "bmc only",
        bootstrapEnabledForSession: () => Boolean(elements.setupSshEnabled.checked && elements.setupBootstrapEnabled.checked),
        collectBootstrapSudoCommandPayload: () => ({ sudo_commands: [], ssh_commands_source_system_id: null }),
        collectSetupPayload: () => ({
          platform: elements.setupPlatform.value, ssh_enabled: elements.setupSshEnabled.checked,
          ssh_host: elements.setupSshHost.value.trim() || null, ssh_port: 22,
          ssh_user: "jbodmap", ssh_strict_host_key_checking: true,
        }),
        currentSetupPlatform, document: { querySelectorAll: () => [] }, elements,
        maybeLoadRecommendedSshUser: () => {},
        platformSupportsBootstrap: (p = currentSetupPlatform()) => !["esxi", "ipmi", "proxmox"].includes(String(p || "").toLowerCase()),
        resolveBootstrapServiceKey: () => ({ service_key_name: "id_test", service_key_path: null, service_public_key: null }),
        syncBootstrapFields: () => {}, syncEsxiHostPrepFields: () => {}, syncKeyMode: () => {}, syncPlatformSpecificSetupFields: () => {},
      }
    );
    return { ...tested, elements };
  }

  // Load order: existing SSH system with distinct API, SSH, and BMC hosts.
  const loaded = buildHarness({ truenasHost: "https://nas.example.test", sshEnabled: true, sshHost: "ssh.example.test", bmcHost: "bmc.example.test" });
  loaded.syncSshFields();
  assert.equal(loaded.elements.setupSshHost.value, "ssh.example.test");
  assert.equal(loaded.elements.setupBootstrapHost.value, "ssh.example.test");
  assert.equal(loaded.collectBootstrapPayload().host, "ssh.example.test");

  // Enable order: new form with API and BMC hosts, blank SSH and bootstrap hosts.
  const enabled = buildHarness({ truenasHost: "https://nas.example.test", sshEnabled: true, bmcHost: "bmc.example.test" });
  enabled.syncSshFields();
  assert.equal(enabled.elements.setupSshHost.value, "nas.example.test");
  assert.equal(enabled.elements.setupBootstrapHost.value, "nas.example.test");
  assert.equal(enabled.collectBootstrapPayload().host, "nas.example.test");
  enabled.elements.setupBmcHost.value = "bmc-updated.example.test";
  enabled.syncBmcFields();
  enabled.syncSshFields();
  assert.equal(enabled.elements.setupSshHost.value, "nas.example.test");
  assert.equal(enabled.elements.setupBootstrapHost.value, "nas.example.test");

  // Explicit setup override is preserved across BMC and SSH syncs.
  enabled.elements.setupBootstrapHost.value = "override.example.test";
  enabled.elements.setupBmcHost.value = "bmc.example.test";
  enabled.syncBmcFields();
  enabled.syncSshFields();
  assert.equal(enabled.elements.setupBootstrapHost.value, "override.example.test");
  assert.equal(enabled.collectBootstrapPayload().host, "override.example.test");

  // BMC-only / no primary host on linux and ipmi never suggests the BMC address.
  const bmcOnlyLinux = buildHarness({ platform: "linux", sshEnabled: true, bmcHost: "bmc.example.test" });
  bmcOnlyLinux.syncSshFields();
  assert.equal(bmcOnlyLinux.elements.setupSshHost.value, "");
  assert.equal(bmcOnlyLinux.elements.setupBootstrapHost.value, "");
  assert.throws(() => bmcOnlyLinux.collectBootstrapPayload(), /Enter an SSH host/i);

  const loadedIpmi = buildHarness({ platform: "ipmi", truenasHost: "bmc.example.test", sshEnabled: true, bmcHost: "bmc.example.test" });
  loadedIpmi.syncSshFields();
  assert.equal(loadedIpmi.elements.setupSshHost.value, "");
  assert.equal(loadedIpmi.elements.setupBootstrapHost.value, "");

  // TLS bundle name fallback uses the primary host, never the BMC.
  assert.equal(buildHarness({ truenasHost: "https://nas.example.test", bmcHost: "bmc.example.test" }).suggestedTlsBundleName(), "nas.example.test");
});

test("host change listeners keep user overrides and ignore BMC or disabled SSH", () => {
  const bmcOnlySource = sourceBetween("  function setupPlatformUsesBmcOnlyHost(", "\n  function platformRequirements");
  const connectionHostSource = sourceBetween("  function normalizeConnectionHost(", "\n  function collectTlsServerName");
  const listenerSource = sourceBetween("    elements.setupTruenasHost?.addEventListener(", "\n    [elements.setupSystemLabel");
  const spyField = (value = "") => {
    const handlers = {};
    return { value, addEventListener(type, fn) { handlers[type] = fn; }, dispatch(type) { handlers[type]?.(); } };
  };
  const elements = sparseElements({
    setupPlatform: { value: "core" }, setupTruenasHost: spyField(""), setupBmcHost: { value: "bmc.example.test" },
    setupSshEnabled: { checked: false }, setupSshHost: spyField(""), setupBootstrapHost: { value: "" },
    setupSshKeyMode: { value: "reuse" }, setupGenerateKeyName: { value: "" }, setupTlsInspectionResult: { textContent: "" },
  });
  loadFunctions([bmcOnlySource, connectionHostSource, listenerSource], ["suggestedConnectionHost"], {
    currentSetupPlatform: () => elements.setupPlatform.value, elements,
    normalizeKeyName: (value) => String(value || "").trim(),
    renderTlsInspection: () => {}, renderTlsServerNameSuggestions: () => {},
    state: { tlsInspection: null }, suggestedKeyName: () => "id_test",
    syncApiSecretReentry: () => {}, syncKeyHelp: () => {}, syncTlsServerNameHelp: () => {}, syncTlsTrustStatus: () => {},
  });

  // SSH off: editing the primary host must not prefill the hidden bootstrap host.
  elements.setupTruenasHost.value = "https://typo.example.test";
  elements.setupTruenasHost.dispatch("change");
  assert.equal(elements.setupSshHost.value, "");
  assert.equal(elements.setupBootstrapHost.value, "");

  // SSH on with BMC present: primary host change fills both blank fields with primary host.
  elements.setupSshEnabled.checked = true;
  elements.setupTruenasHost.value = "https://nas.example.test";
  elements.setupTruenasHost.dispatch("change");
  assert.equal(elements.setupSshHost.value, "nas.example.test");
  assert.equal(elements.setupBootstrapHost.value, "nas.example.test");

  // SSH host change fills blank bootstrap host with the SSH host, not BMC.
  elements.setupBootstrapHost.value = "";
  elements.setupSshHost.value = "ssh.example.test";
  elements.setupSshHost.dispatch("change");
  assert.equal(elements.setupBootstrapHost.value, "ssh.example.test");

  // User-typed bootstrap host is preserved when primary or SSH host changes.
  elements.setupBootstrapHost.value = "override.example.test";
  elements.setupTruenasHost.value = "https://other.example.test";
  elements.setupTruenasHost.dispatch("change");
  elements.setupSshHost.value = "other-ssh.example.test";
  elements.setupSshHost.dispatch("change");
  assert.equal(elements.setupBootstrapHost.value, "override.example.test");
});
