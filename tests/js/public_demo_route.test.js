"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/app.js"), "utf8");
const BASE_TEMPLATE = fs.readFileSync(path.join(ROOT, "app/templates/base.html"), "utf8");
const { SKIP_REASON, currentSourceDemo } = require("./current_source_demo");

const PUBLIC_DEMO = currentSourceDemo();

function functionSource(name) {
  const patterns = [`async function ${name}(`, `function ${name}(`];
  const start = patterns.reduce((found, pattern) => {
    const index = APP_SOURCE.indexOf(pattern);
    return found === -1 || (index !== -1 && index < found) ? index : found;
  }, -1);
  assert.notEqual(start, -1, `function ${name} must exist`);
  const parametersEnd = APP_SOURCE.indexOf(")", start);
  const bodyStart = APP_SOURCE.indexOf("{", parametersEnd);
  let depth = 0;
  let quote = null;
  for (let index = bodyStart; index < APP_SOURCE.length; index += 1) {
    const character = APP_SOURCE[index];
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
      if (depth === 0) return APP_SOURCE.slice(start, index + 1);
    }
  }
  assert.fail(`function ${name} must have a complete body`);
}

function loadFunction(name, context = {}) {
  const sandbox = vm.createContext({ ...context });
  vm.runInContext(`${functionSource(name)}\nthis.__loaded = ${name};`, sandbox, {
    filename: `${name}.behavior.js`,
  });
  return sandbox.__loaded;
}

test("live Storage Fabric link preserves the server-provided root path", () => {
  const sasFabricViewLink = {};
  const updateSasFabricViewLink = loadFunction("updateSasFabricViewLink", {
    bootstrap: { sasFabricViewUrl: "/truenas-jbod-ui/sas-fabric" },
    state: { snapshotMode: false },
    sasFabricViewLink,
    buildScopedUrl: (url) => `${url}?system_id=demo`,
  });

  updateSasFabricViewLink();

  assert.equal(sasFabricViewLink.href, "/truenas-jbod-ui/sas-fabric?system_id=demo");
});

test("snapshot SSH status preserves disabled, success, and captured failure states", () => {
  const snapshotSshStatus = loadFunction("snapshotSshStatus");

  assert.deepEqual(
    { ...snapshotSshStatus({ enabled: false, ok: true }) },
    { className: "status-chip snapshot", textContent: "SSH: off at capture" },
  );
  assert.deepEqual(
    { ...snapshotSshStatus({ enabled: true, ok: true }) },
    { className: "status-chip snapshot", textContent: "SSH: OK at capture" },
  );
  assert.deepEqual(
    { ...snapshotSshStatus({ enabled: true, ok: false }) },
    { className: "status-chip error", textContent: "SSH: error at capture" },
  );
});

test("main page links to the project logo in its static directory", () => {
  assert.ok(BASE_TEMPLATE.includes(`<link rel="icon" type="image/svg+xml" href="{{ url_for('static', path='logo.svg') }}">`));
  assert.deepEqual(fs.readFileSync(path.join(ROOT, "app/static/logo.svg")),
    fs.readFileSync(path.join(ROOT, "docs/images/logo.svg")));
});

test("generated public demo uses an inline favicon", { skip: PUBLIC_DEMO === null && SKIP_REASON }, () => {
  assert.match(PUBLIC_DEMO, /<link\s+rel="icon"\s+href="data:[^"]*">/);
});
