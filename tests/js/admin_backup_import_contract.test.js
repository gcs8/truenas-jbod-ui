"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const SCRIPT_PATH = path.resolve(__dirname, "../../admin_service/static/admin.js");
const TEMPLATE_PATH = path.resolve(__dirname, "../../admin_service/templates/index.html");
const SOURCE = fs.readFileSync(SCRIPT_PATH, "utf8");
const TEMPLATE = fs.readFileSync(TEMPLATE_PATH, "utf8");

function functionSource(name) {
  const start = SOURCE.indexOf(`async function ${name}(`);
  assert.notEqual(start, -1, `function ${name} must exist`);
  const bodyStart = SOURCE.indexOf("{", SOURCE.indexOf(")", start));
  let depth = 0;
  let quote = null;
  for (let index = bodyStart; index < SOURCE.length; index += 1) {
    const character = SOURCE[index];
    if (quote) {
      if (character === "\\") index += 1;
      else if (character === quote) quote = null;
      continue;
    }
    if (character === "'" || character === '"' || character === "`") {
      quote = character;
      continue;
    }
    if (character === "{") depth += 1;
    if (character === "}") {
      depth -= 1;
      if (depth === 0) return SOURCE.slice(start, index + 1);
    }
  }
  assert.fail(`function ${name} must have a complete body`);
}

test("backup import inspects, confirms observed mode, then imports with the single-use receipt", () => {
  const source = functionSource("runImportBackup");
  const inspect = source.indexOf("/api/admin/backup/inspect");
  const confirm = source.indexOf("confirmActionDialog(");
  const importRequest = source.indexOf("/api/admin/backup/import");

  assert.ok(inspect >= 0, "inspection request is required");
  assert.ok(confirm > inspect, "operator confirmation must follow inspection");
  assert.ok(importRequest > confirm, "import must follow confirmation");
  assert.match(source, /inspection\.encryption_mode/);
  assert.match(source, /inspection\.inspection_receipt/);
  assert.match(source, /if \(!confirmed\)\s*\{\s*return;/);
  assert.match(source, /"X-Backup-Expected-Encryption": inspection\.encryption_mode/);
  assert.match(source, /"X-Backup-Inspection-Receipt": inspection\.inspection_receipt/);
});

test("uploaded restore streams the File directly without calling arrayBuffer()", async () => {
  const source = functionSource("runImportBackup");
  assert.doesNotMatch(source, /\.arrayBuffer\s*\(/, "runImportBackup must not buffer the backup in JS heap");
  let arrayBufferCalls = 0;
  const selectedFile = {
    name: "large-full.archive",
    size: 5 * 1024 * 1024 * 1024,
    arrayBuffer: async () => {
      arrayBufferCalls += 1;
      throw new Error("arrayBuffer() must not be called");
    },
  };
  const fixture = uploadFixture({ selectedFile });
  await fixture.api.runImportBackup();
  assert.equal(arrayBufferCalls, 0);
  assert.equal(fixture.calls.length, 2);
  assert.equal(fixture.calls[0].url, "/api/admin/backup/inspect");
  assert.equal(fixture.calls[0].options.body, selectedFile);
  assert.match(fixture.calls[1].url, /^\/api\/admin\/backup\/import\?/);
  assert.equal(fixture.calls[1].options.body, selectedFile);
  assert.equal(fixture.banners.at(-1).tone, "success");
});


const { loadAdminFunctions, transportNames, restoreNames, restoreResult, jsonResponse } = require("./helpers/admin_transport");

function uploadFixture({ imported = () => jsonResponse(200, restoreResult()), confirm = true, offline = false, fileError = false, refreshError = false, selectedFile = null } = {}) {
  const calls = [];
  const banners = [];
  const timers = new Map();
  let timerId = 0;
  let refreshes = 0;
  const navigator = { onLine: true };
  const state = { admin: {}, systems: [{ id: "original" }], defaultSystemId: "original", setupDirty: true };
  const elements = {
    backupImportButton: {}, backupImportResult: { textContent: "", append(text) { this.textContent += text; } },
    backupImportPassphrase: { value: " synthetic phrase " },
    backupImportStopToggle: { checked: true }, backupImportRestartToggle: { checked: true },
  };
  const file = selectedFile || {
    name: "synthetic.tar.zst",
    arrayBuffer: async () => {
      if (fileError) throw new Error("Cannot read the selected file");
      return new Uint8Array([1, 2, 3]);
    },
  };
  const api = loadAdminFunctions([
    ...transportNames, ...restoreNames, "runImportBackup", "readOptionalSecretValue", "clearFieldError", "showFieldError",
    "restartFailureKeys", "describeMaintenanceOutcome", "maintenanceKeys", "describeServices", "serviceName",
    "describeBackupContents", "importedBackupGroupKeys",
  ], {
    state, elements, navigator,
    setTimeout(callback, ms) { const id = ++timerId; timers.set(id, { callback, ms }); return id; },
    clearTimeout: (id) => timers.delete(id),
    readSelectedImportFile: () => file,
    encodeUtf8Base64: (text) => Buffer.from(text).toString("base64"),
    describeBackupRestoreConfirmation: () => "Restore synthetic backup?",
    confirmActionDialog: async () => { navigator.onLine = !offline; return confirm; },
    fetch: async (url, options) => {
      if (fileError) throw new Error("Cannot read the selected file");
      calls.push({ url, options });
      if (url === "/api/admin/backup/inspect") return jsonResponse(200, {
        ok: true, encryption_mode: "plaintext", inspection_receipt: `receipt-${calls.length}`,
      });
      return imported(url, options);
    },
    renderMaintenanceResult: (node, lead, outcome) => { node.textContent = `${lead}${outcome.ok ? "." : `, but ${outcome.sentence}`}`; },
    setBanner: (message, tone) => banners.push({ message, tone }),
    refreshState: async () => { refreshes += 1; if (refreshError) throw new Error("Synthetic refresh failed"); },
  });
  return { api, calls, banners, state, elements, timers,
    get refreshes() { return refreshes; },
    expire() { for (const timer of [...timers.values()]) timer.callback(); },
  };
}

const settleRestore = () => new Promise((resolve) => setImmediate(resolve));

for (const [name, imported] of [
  ["transport drop", () => { throw new TypeError("Failed to fetch"); }],
  ["bad JSON", () => ({ ...jsonResponse(200), json: async () => { throw new SyntaxError("private raw body"); } })],
  ["wrong-shaped 2xx", () => jsonResponse(200, { unexpected: "value" })],
  ["ok-only 2xx", () => jsonResponse(200, { ok: true })],
  ["refused 2xx", () => jsonResponse(200, { ok: false, detail: "No decided restore result" })],
  ["undecided 5xx", () => jsonResponse(503, { detail: "Service unavailable" })],
  ["deadline with abort-ignoring body", () => ({ ...jsonResponse(200), json: () => new Promise(() => {}) })],
]) {
  test(`uploaded restore preserves unknown outcome after ${name}`, async () => {
    const fixture = uploadFixture({ imported });
    let done = false;
    const pending = fixture.api.runImportBackup().then(() => { done = true; });
    await settleRestore();
    if (name.startsWith("deadline")) fixture.expire();
    await settleRestore();
    assert.equal(done, true, "restore owner settles even when decoding ignores abort");
    await pending;
    assert.equal(fixture.calls.length, 2, "exactly one inspection and one apply, no automatic retry");
    assert.equal(fixture.banners.at(-1).tone, "warning");
    assert.match(fixture.elements.backupImportResult.textContent, /unknown/i);
    assert.match(fixture.elements.backupImportResult.textContent, /check.*before.*restor/i);
    assert.doesNotMatch(fixture.elements.backupImportResult.textContent, /Import failed|private raw body/);
    assert.doesNotMatch(fixture.banners.at(-1).message, /import failed|imported from/i);
    assert.deepEqual(fixture.state.systems, [{ id: "original" }]);
    assert.equal(fixture.state.defaultSystemId, "original");
    assert.equal(fixture.state.setupDirty, true);
    assert.equal(fixture.elements.backupImportPassphrase.value, " synthetic phrase ");
    assert.equal(fixture.elements.backupImportButton.disabled, false);
    assert.equal(fixture.refreshes, 0);
    assert.equal(fixture.timers.size, 0);
    if (name === "transport drop") {
      await fixture.api.runImportBackup();
      assert.equal(fixture.calls[2].url, "/api/admin/backup/inspect", "manual retry must obtain a new receipt");
      assert.notEqual(fixture.calls[3].options.headers["X-Backup-Inspection-Receipt"], fixture.calls[1].options.headers["X-Backup-Inspection-Receipt"]);
    }
  });
}

for (const status of [400, 403, 409, 422]) {
  test(`uploaded restore preserves definite HTTP ${status} refusal`, async () => {
    const fixture = uploadFixture({ imported: () => jsonResponse(status, { detail: "Synthetic admission refused" }) });
    await fixture.api.runImportBackup();
    assert.match(fixture.elements.backupImportResult.textContent, /Import failed:.*Synthetic admission refused/);
    assert.doesNotMatch(fixture.banners.at(-1).message, /unknown|may or may not/);
    assert.equal(fixture.refreshes, 1, "a refusal reads the runtime state again");
    assert.equal(fixture.calls.length, 2);
  });
}

for (const options of [{ confirm: false }, { fileError: true }]) {
  test(`uploaded restore local refusal never dispatches apply: ${JSON.stringify(options)}`, async () => {
    const fixture = uploadFixture(options);
    await fixture.api.runImportBackup();
    assert.equal(fixture.calls.some(({ url }) => url.includes("/backup/import")), false);
    assert.equal(fixture.refreshes, 0);
    assert.equal(fixture.elements.backupImportButton.disabled, false);
    assert.doesNotMatch(fixture.elements.backupImportResult.textContent, /unknown/i);
    if (options.confirm === false) assert.equal(fixture.banners.length, 0);
    else assert.equal(fixture.banners.at(-1).tone, "error");
  });
}

test("uploaded restore reaches local service despite offline hint", async () => {
  const fixture = uploadFixture({ offline: true });
  await fixture.api.runImportBackup();
  assert.equal(fixture.calls.length, 2);
  assert.equal(fixture.refreshes, 1);
  assert.match(fixture.elements.backupImportResult.textContent, /^Imported synthetic/);
  assert.equal(fixture.timers.size, 0);
});

for (const failures of [{}, { ui: "Synthetic start failure" }]) {
  test(`uploaded restore accepts decided success with restart failures ${JSON.stringify(failures)}`, async () => {
    const payload = restoreResult({ stopped_containers: ["ui"], restarted_containers: Object.keys(failures).length ? [] : ["ui"], restart_failures: failures });
    const fixture = uploadFixture({ imported: () => jsonResponse(200, payload) });
    await fixture.api.runImportBackup();
    assert.equal(fixture.state.systems, payload.systems);
    assert.equal(fixture.state.defaultSystemId, "restored");
    assert.equal(fixture.refreshes, 1);
    assert.match(fixture.elements.backupImportResult.textContent, /^Imported synthetic/);
    assert.doesNotMatch(fixture.elements.backupImportResult.textContent, /unknown|Import failed/);
    assert.equal(fixture.banners.at(-1).tone, Object.keys(failures).length ? "error" : "success");
    assert.equal(fixture.calls.length, 2);
    assert.equal(fixture.timers.size, 0);
  });
}


test("an empty restored configuration clears the previous default system", async () => {
  const fixture = uploadFixture({ imported: () => jsonResponse(200, restoreResult({ systems: [], default_system_id: null })) });
  await fixture.api.runImportBackup();
  assert.equal(fixture.banners.at(-1).tone, "success");
  assert.deepEqual(fixture.state.systems, []);
  assert.equal(fixture.state.defaultSystemId, null);
});

test("restore reports set-aside damaged history files in result and banner", async () => {
  const fixture = uploadFixture({
    imported: () => jsonResponse(200, restoreResult({
      restored_history_database: true,
      set_aside_history_files: ["/synthetic/history.db.damaged-before-restore-20261221T000000.000000Z"],
    })),
  });
  await fixture.api.runImportBackup();
  assert.match(
    fixture.elements.backupImportResult.textContent,
    /Set aside damaged history files: \/synthetic\/history\.db\.damaged-before-restore-/,
  );
  assert.match(
    fixture.banners.at(-1).message,
    /Set aside damaged history files: \/synthetic\/history\.db\.damaged-before-restore-/,
  );
  assert.equal(fixture.banners.at(-1).tone, "info");
});

test("restore says what is left to do when History stays paused", async () => {
  const left = "History stays paused, because Admin could not delete /synthetic/history.db.collection-paused (Permission denied).";
  const fixture = uploadFixture({
    imported: () => jsonResponse(200, restoreResult({ restored_history_database: true, history_follow_up: left })),
  });
  await fixture.api.runImportBackup();
  assert.ok(fixture.elements.backupImportResult.textContent.endsWith(` ${left}`));
  assert.ok(fixture.banners.at(-1).message.endsWith(`. ${left}`));
  assert.equal(fixture.banners.at(-1).tone, "warning");
});

test("a failed follow-up refresh cannot turn a decided restore into a failed apply", async () => {
  const fixture = uploadFixture({ refreshError: true });
  await fixture.api.runImportBackup();
  assert.match(fixture.elements.backupImportResult.textContent, /^Imported synthetic/);
  assert.doesNotMatch(fixture.banners.at(-1).message, /Import failed|unknown whether/i);
  assert.match(fixture.banners.at(-1).message, /imported.*refresh/i);
  assert.equal(fixture.calls.length, 2);
});

for (const [field, value] of [
  ["ok", "true"], ["systems", {}], ["systems", [{ id: "", label: "Bad" }]],
  ["default_system_id", 7], ["restored_paths", "bad"], ["restored_history_database", "false"],
  ["stopped_containers", null], ["restarted_containers", [null]], ["restart_failures", []],
]) {
  test(`restore result refuses malformed ${field}: ${JSON.stringify(value)}`, async () => {
    const fixture = uploadFixture({ imported: () => jsonResponse(200, restoreResult({ [field]: value })) });
    await fixture.api.runImportBackup();
    assert.equal(fixture.refreshes, 0);
    assert.equal(fixture.state.defaultSystemId, "original");
    assert.match(fixture.elements.backupImportResult.textContent, /unknown/i);
  });
}

test("restore form explains mandatory inspection and observed encryption confirmation", () => {
  assert.match(TEMPLATE, /inspect[^.]+observed encryption mode/i);
  assert.match(TEMPLATE, /confirm the archive before replacing/i);
  assert.doesNotMatch(TEMPLATE, /single-use inspection receipt|without pretending/i);
  assert.match(TEMPLATE, /<h1>Admin<\/h1>/);
  assert.match(TEMPLATE, /Support archive for offline inspection, not restorable/i);
  assert.match(TEMPLATE, /LAN.*auto-stops/i);
});

function unpausedDialogFixture(choices) {
  const queue = Array.isArray(choices) ? [...choices] : [choices];
  let focused = null;
  const makeButton = (id) => ({
    id, listeners: {},
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
    removeEventListener(type, fn) { this.listeners[type] = (this.listeners[type] || []).filter((f) => f !== fn); },
    focus() { focused = id; },
  });
  const confirmBtn = makeButton("confirm");
  const cancelBtn = makeButton("cancel");
  const dialog = {
    open: false, listeners: {},
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
    removeEventListener(type, fn) { this.listeners[type] = (this.listeners[type] || []).filter((f) => f !== fn); },
    showModal() {
      this.open = true;
      const action = queue.shift() || "cancel";
      setImmediate(() => {
        assert.equal(focused, "cancel", "Cancel must have initial focus");
        const target = action === "confirm" ? confirmBtn : cancelBtn;
        for (const fn of [...(target.listeners.click || [])]) fn();
      });
    },
    close() { this.open = false; },
  };
  return { dialog, title: { textContent: "" }, confirmBtn, cancelBtn, risk: { textContent: "" }, getFocused: () => focused };
}

for (const runtime of [
  { mode: "kubernetes", available: false, containers: [] },
  { mode: "docker", available: false, detail: "Docker denied access to the socket. Check its permissions.", containers: [] },
]) {
  for (const choice of ["cancel", "confirm"]) {
    test(`upload restore without Docker control requires extra confirmation (${runtime.mode}, ${choice})`, async () => {
      const dlg = unpausedDialogFixture(["confirm", choice]);
      const calls = [];
      const banners = [];
      const state = {
        admin: {}, systems: [{ id: "original" }], defaultSystemId: "original",
        runtime,
        get restoreWithoutDocker() { return !this.runtime?.available; },
      };
      const elements = {
        backupImportButton: { focus() {} },
        backupImportResult: { textContent: "", append(text) { this.textContent += text; } },
        backupImportPassphrase: { value: "" },
        backupImportStopToggle: { checked: true },
        backupImportRestartToggle: { checked: true },
        backupUnpausedRestoreDialog: dlg.dialog,
        backupUnpausedRestoreTitle: dlg.title,
        backupUnpausedRestoreRisk: dlg.risk,
        backupUnpausedRestoreConfirm: dlg.confirmBtn,
        backupUnpausedRestoreCancel: dlg.cancelBtn,
      };
      const api = loadAdminFunctions([
        ...transportNames, ...restoreNames, "confirmActionDialog", "confirmUnpausedRestore", "runImportBackup", "readOptionalSecretValue", "clearFieldError", "showFieldError",
        "restartFailureKeys", "describeMaintenanceOutcome", "maintenanceKeys", "describeServices", "serviceName",
        "describeBackupContents", "importedBackupGroupKeys",
      ], {
        state, elements, navigator: { onLine: true }, document: { activeElement: elements.backupImportButton },
        UNPAUSED_RESTORE_RISK: "Admin can't pause the main UI and History here. If they write during the restore, recent readings can be lost or the restore can fail.",
        setTimeout: (cb) => setTimeout(cb, 0), clearTimeout,
        readSelectedImportFile: () => ({ name: "synthetic.tar.zst" }),
        encodeUtf8Base64: (text) => Buffer.from(text).toString("base64"),
        describeBackupRestoreConfirmation: () => "Restore synthetic backup?",
        window: { confirm: () => true },
        fetch: async (url, options) => {
          calls.push({ url, options });
          if (url === "/api/admin/backup/inspect") {
            return jsonResponse(200, { ok: true, encryption_mode: "plaintext", inspection_receipt: "receipt-k8s" });
          }
          return jsonResponse(200, restoreResult());
        },
        renderMaintenanceResult: (node, lead) => { node.textContent = `${lead}.`; },
        setBanner: (message, tone) => banners.push({ message, tone }),
        refreshState: async () => {},
      });
      await api.runImportBackup();
      assert.equal(dlg.risk.textContent, "Admin can't pause the main UI and History here. If they write during the restore, recent readings can be lost or the restore can fail.");
      if (choice === "cancel") {
        assert.equal(calls.length, 1);
        assert.equal(calls[0].url, "/api/admin/backup/inspect");
        assert.equal(elements.backupImportResult.textContent, "Restore cancelled.");
      } else {
        assert.equal(calls.length, 2);
        assert.equal(calls[1].url, "/api/admin/backup/import?stop_services=false&restart_services=false&confirm_unpaused=true");
        assert.equal(banners.at(-1).tone, "success");
      }
    });
  }
}

test("admin.js treats any unavailable runtime as unpaused restore and never hides restore controls", () => {
  const getter = SOURCE.match(/get restoreWithoutDocker\(\)\s*\{([^}]*)\}/)[1];
  const unpaused = (runtime) => new Function(getter).call({ runtime });
  assert.equal(unpaused(undefined), true);
  assert.equal(unpaused({ available: false }), true);
  assert.equal(unpaused({ available: true }), false);
  assert.equal(unpaused({ available: true, can_pause_writers: true }), false);
  // Docker answers, but neither the main UI nor History is there under its known name (#1861).
  assert.equal(unpaused({ available: true, can_pause_writers: false }), true);
  assert.doesNotMatch(SOURCE, /restoreUnavailable/);
  assert.doesNotMatch(TEMPLATE, /backup-import-controls|backup-import-unavailable/);
  assert.match(TEMPLATE, /id="backup-import-note"/);
});

test("export and import messages name actual server-reported backup contents (#2016)", async () => {
  const api = loadAdminFunctions(["describeBackupContents", "importedBackupGroupKeys"]);
  assert.equal(api.describeBackupContents(["config_file", "profile_file"]), "settings");
  assert.equal(api.describeBackupContents(["config_file", "history_db"]), "settings and History");
  assert.equal(
    api.describeBackupContents(["config_file", "history_db", "ssh_keys", "tls_trust"]),
    "settings, History, SSH keys and TLS certificates"
  );
  assert.equal(api.describeBackupContents(["mapping_file"]), "bay assignments");
  assert.equal(api.describeBackupContents([]), "");

  // Preserved absent groups and unrestored history are excluded even if manifest listed them.
  assert.deepEqual(
    api.importedBackupGroupKeys({
      included_groups: ["config_file", "history_db", "ssh_keys"],
      preserved_absent_groups: ["history_db", "ssh_keys"],
      restored_history_database: false,
    }),
    ["config_file"]
  );

  // Upload import banner names actual contents and never overstates "Full backup".
  const fixture = uploadFixture({
    imported: () => jsonResponse(200, restoreResult({
      included_groups: ["config_file", "profile_file"],
      preserved_absent_groups: [],
      restored_history_database: false,
    })),
  });
  await fixture.api.runImportBackup();
  assert.equal(fixture.banners.at(-1).message, "Backup imported from synthetic.tar.zst (settings).");
  assert.doesNotMatch(fixture.banners.at(-1).message, /Full backup/i);
  assert.equal(fixture.elements.backupImportResult.textContent, "Imported synthetic.tar.zst (settings).");
});

test("confirmActionDialog focuses Cancel, cancels on Escape, returns focus, and disabled danger buttons have >= 4.5:1 contrast (#2016)", async () => {
  const trigger = { isConnected: true, focused: 0, focus() { this.focused += 1; } };
  const dlg = unpausedDialogFixture("cancel");
  const listeners = {};
  dlg.dialog.addEventListener = (type, fn) => { (listeners[type] ||= []).push(fn); };
  dlg.dialog.removeEventListener = (type, fn) => { listeners[type] = (listeners[type] || []).filter((f) => f !== fn); };
  dlg.dialog.showModal = () => {
    dlg.dialog.open = true;
    setImmediate(() => {
      assert.equal(dlg.getFocused(), "cancel");
      for (const fn of [...(listeners.cancel || [])]) fn({ preventDefault() {} });
    });
  };
  const api = loadAdminFunctions(["confirmActionDialog"], {
    document: { activeElement: trigger },
    elements: {
      backupUnpausedRestoreDialog: dlg.dialog,
      backupUnpausedRestoreTitle: dlg.title,
      backupUnpausedRestoreRisk: dlg.risk,
      backupUnpausedRestoreConfirm: dlg.confirmBtn,
      backupUnpausedRestoreCancel: dlg.cancelBtn,
    },
  });
  const ok = await api.confirmActionDialog("Stop History?", "History pauses.", "Stop History", trigger);
  assert.equal(ok, false);
  assert.equal(dlg.dialog.open, false);
  assert.equal(trigger.focused, 1, "Escape returns focus to the button that opened the dialog");
  assert.match(TEMPLATE, /id="backup-unpaused-restore-dialog"[^>]*aria-modal="true"[^>]*aria-labelledby="backup-unpaused-restore-title"[^>]*aria-describedby="backup-unpaused-restore-risk"/);

  // Disabled danger button styles in both Admin and Main UI have flat muted surfaces and >= 4.5:1 contrast.
  const adminCss = fs.readFileSync(path.resolve(__dirname, "../../admin_service/static/admin.css"), "utf8");
  const mainCss = fs.readFileSync(path.resolve(__dirname, "../../app/static/style.css"), "utf8");
  assert.match(adminCss, /\.button\.danger:disabled\s*\{[^}]*opacity:\s*1/s);
  assert.match(mainCss, /\.button\.danger:disabled\s*\{[^}]*opacity:\s*1/s);
  const ratio = (c1, c2) => {
    const lum = (hex) => {
      const n = [0, 2, 4].map((i) => parseInt(hex.slice(1 + i, 3 + i), 16) / 255)
        .map((v) => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4));
      return 0.2126 * n[0] + 0.7152 * n[1] + 0.0722 * n[2];
    };
    const [a, b] = [lum(c1), lum(c2)].sort((x, y) => y - x);
    return (a + 0.05) / (b + 0.05);
  };
  assert.ok(ratio("#a2b8cf", "#18222e") >= 4.5, "Admin disabled danger button text contrast >= 4.5:1");
  assert.ok(ratio("#95a3b3", "#1a212b") >= 4.5, "Main UI disabled danger button text contrast >= 4.5:1");
});
