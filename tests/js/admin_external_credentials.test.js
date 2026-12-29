"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const { loadAdminFunctions } = require("./helpers/admin_transport");

// Admin and the main UI share one config on Compose. Only a managed install can give the main UI a credential Admin doesn't see.
const INSTALLS = [
  { name: "Compose", admin: { config_managed: false }, runtime: { mode: "docker" }, external: false },
  { name: "Kubernetes", admin: { config_managed: false }, runtime: { mode: "kubernetes" }, external: true },
  { name: "managed settings", admin: { config_managed: true }, runtime: { mode: "docker" }, external: true },
];

function field(value = "") {
  const classes = new Set();
  return {
    value, placeholder: "", textContent: "", checked: false,
    classList: { contains: (name) => classes.has(name), toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)) },
    setAttribute() {}, removeAttribute() {}, focus() {},
  };
}

function editor(install) {
  const systems = [
    { id: "with-key", platform: "core", truenas_host: "https://one.example.test", api_key_configured: true },
    { id: "without-key", platform: "core", truenas_host: "https://two.example.test" },
  ];
  const elements = {
    setupPlatform: field("core"), setupTruenasHost: field(), setupApiUser: field(), setupVerifySsl: field(),
    setupTlsCaBundlePath: field(), setupApiKey: field(), setupApiPassword: field(), setupSshPassword: field(),
    setupSshSudoPassword: field(), setupBmcPassword: field(), setupApiSecretReentryNote: field(),
  };
  const state = { admin: install.admin, runtime: install.runtime, loadedSystemId: null };
  const api = loadAdminFunctions([
    "savedSecretConfigured", "setRedactedSecretField", "secretFields", "redactSecretFields", "credentialsCanBeExternal",
    "savedSecretPlaceholder", "apiEndpointIdentity", "apiCredentialSettingsChanged", "syncApiSecretReentry",
  ], {
    elements, state,
    getSystemById: (id) => systems.find((system) => system.id === id) || null,
    isEditingLoadedSystem: () => true,
    currentSetupPlatform: () => "core",
    platformSupportsSavedSudo: () => true,
    collectTlsServerName: () => "",
  });
  const select = (id) => {
    const system = systems.find((item) => item.id === id);
    state.loadedSystemId = id;
    elements.setupTruenasHost.value = system.truenas_host;
    api.redactSecretFields(system);
    api.syncApiSecretReentry();
  };
  return { api, elements, select };
}

for (const install of INSTALLS) {
  const expected = install.external ? "Not visible to Admin" : "";

  test(`${install.name}: a system without a saved credential has the same hint in any order`, () => {
    const direct = editor(install);
    direct.select("without-key");
    assert.equal(direct.elements.setupApiKey.placeholder, expected);
    assert.equal(direct.elements.setupSshPassword.placeholder, expected);

    const after = editor(install);
    after.select("with-key");
    assert.equal(after.elements.setupApiKey.placeholder, "Saved value retained unless replaced");
    after.elements.setupTruenasHost.value = "https://other.example.test";
    after.api.syncApiSecretReentry();
    assert.match(after.elements.setupApiKey.placeholder, /Enter the API key again/);
    after.select("without-key");
    assert.equal(after.elements.setupApiKey.placeholder, expected);
  });

  test(`${install.name}: loading QuantaStor nodes without a password`, async () => {
    const banners = [];
    const api = loadAdminFunctions(["discoverQuantastorHaNodes", "credentialsCanBeExternal"], {
      elements: { setupHaEnabled: { checked: true }, setupApiPassword: field() },
      state: { admin: install.admin, runtime: install.runtime },
      currentSetupPlatform: () => "quantastor",
      syncHaNodesFromInputs() {},
      collectSetupPayload: () => ({ api_password: "" }),
      setBanner: (text) => banners.push(text),
    });
    await api.discoverQuantastorHaNodes();
    const text = "Enter the QuantaStor API password to load nodes.";
    assert.deepEqual(banners, [install.external ? `${text} Admin can't use credentials supplied only to the main UI.` : text]);
  });
}
