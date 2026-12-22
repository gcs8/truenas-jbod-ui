"use strict";

// The profile and layout model of the admin page lives in its own script
// (admin_profile_model.js): it loads on its own, admin.js keeps every old name
// bound to it, and the page loads it first. Nothing it computes changed.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const MODEL_PATH = path.join(ROOT, "admin_service/static/admin_profile_model.js");
const ADMIN_PATH = path.join(ROOT, "admin_service/static/admin.js");
const BASE = fs.readFileSync(path.join(ROOT, "admin_service/templates/base.html"), "utf8");
const MODEL_NAMES = [
  "countSlots", "buildRectangularProfileLayout", "profileSlotNumberBase", "formatProfileSlotLabel",
  "serializeProfileLayoutText", "parseProfileLayoutText",
  "layoutsEqual", "detectGeneratedLayoutOrdering", "buildProfileRows", "normalizeProfilePreviewRows",
  "normalizeProfilePreviewRowGroups", "inferProfilePreviewDriveScale", "slugify", "splitDelimitedLines",
  "serializeDelimitedLines", "normalizeSlotLabelMap", "ALLOWED_M2_SIZES", "normalizeSlotSizeMap",
  "parseSlotLabelsText", "serializeSlotLabelsText", "describeUnknownSlotLabelBays",
  "parseSlotSizesText", "serializeSlotSizesText",
];

function browserModel() {
  const context = vm.createContext({});
  vm.runInContext(fs.readFileSync(MODEL_PATH, "utf8"), context, { filename: MODEL_PATH });
  return context.AdminProfileModel;
}

test("the profile model loads on its own, as a browser script and as a CommonJS module", () => {
  const page = browserModel();
  assert.deepEqual(Object.keys(page), MODEL_NAMES);
  const loaded = require("node:child_process").execFileSync(process.execPath, ["-e", [
    `const api = require(${JSON.stringify(MODEL_PATH)});`,
    "const files = Object.keys(require.cache).map((name) => require('node:path').basename(name));",
    "process.stdout.write(JSON.stringify({ files, names: Object.keys(api) }));",
  ].join("\n")], { encoding: "utf8" });
  const result = JSON.parse(loaded);
  assert.deepEqual(result.files, ["admin_profile_model.js"]);
  assert.deepEqual(result.names, MODEL_NAMES);
});

test("the model owns no page, request or saved state", () => {
  const source = fs.readFileSync(MODEL_PATH, "utf8");
  for (const pattern of [/\bdocument\b/, /\bwindow\b/, /\bfetch\w*\(/, /\bstate\.\w/, /\belements\./, /setTimeout/, /\.present\b/, /require\(/]) {
    assert.doesNotMatch(source, pattern);
  }
});

test("admin.js defines none of the moved names and binds every one from the model", () => {
  const admin = fs.readFileSync(ADMIN_PATH, "utf8");
  for (const name of MODEL_NAMES) {
    assert.doesNotMatch(admin, new RegExp(`(?:function|const|let|var) ${name}\\b`), name);
  }
  const binding = admin.match(/^  const \{([^}]*)\} = globalThis\.AdminProfileModel;$/m);
  assert.ok(binding, "admin.js must bind the model's names");
  assert.deepEqual(binding[1].split(",").map((name) => name.trim()).filter(Boolean), MODEL_NAMES);
  assert.ok(admin.indexOf(binding[0]) < admin.indexOf("\n  function "), "the names are bound before any admin.js function");
});

test("base.html loads the profile model before admin.js", () => {
  const modelAt = BASE.indexOf("path='admin_profile_model.js'");
  assert.ok(modelAt > 0 && modelAt < BASE.indexOf("path='admin.js'"));
  assert.match(BASE, /<script src="\{\{ url_for\('static', path='admin_profile_model\.js'\) \}\}" defer><\/script>/);
});

test("layout text keeps its padding, gaps, limits and error wording", () => {
  const api = require(MODEL_PATH);
  assert.equal(api.profileSlotNumberBase(null), 0);
  assert.equal(api.profileSlotNumberBase(null, 1), 1);
  assert.equal(api.profileSlotNumberBase({ slot_number_base: 1 }), 1);
  assert.equal(api.profileSlotNumberBase({ slot_number_base: 0 }, 1), 0);
  assert.equal(api.profileSlotNumberBase("1"), 1);
  assert.equal(api.profileSlotNumberBase("bad"), 0);
  assert.equal(api.profileSlotNumberBase("bad", 1), 1);
  assert.equal(api.formatProfileSlotLabel(0, { slot_number_base: 1 }), "01");
  assert.equal(api.formatProfileSlotLabel(0, null), "00");
  assert.equal(api.formatProfileSlotLabel(0, null, 2, 1), "01");
  assert.equal(api.serializeProfileLayoutText([[null, 9, 10], [0]]), "-- 09 10\n00");
  assert.equal(api.serializeProfileLayoutText([[null, 0, 1], [9]], 1), "-- 01 02\n10");
  assert.deepEqual(api.parseProfileLayoutText("1 -- 0\n", 1, 3, 2), { layout: [[1, null, 0]], error: null });
  assert.deepEqual(api.parseProfileLayoutText("01 02\n03 04", 2, 2, 4, 1), { layout: [[0, 1], [2, 3]], error: null });
  const belowFirst = api.parseProfileLayoutText("0 1", 1, 2, 2, 1);
  assert.equal(belowFirst.layout, null);
  assert.match(belowFirst.error, /\b0\b.*\b1\b/);
  const pastLastZero = api.parseProfileLayoutText("1 2 3 4", 1, 4, 4, 0);
  assert.equal(pastLastZero.layout, null);
  assert.match(pastLastZero.error, /\b4\b.*\b3\b/);
  const pastLastOne = api.parseProfileLayoutText("2 3 4 5", 1, 4, 4, 1);
  assert.equal(pastLastOne.layout, null);
  assert.match(pastLastOne.error, /\b5\b.*\b4\b/);
  assert.deepEqual(api.parseProfileLayoutText("43 44", 1, 2, 2, 1, 43), { layout: [[42, 43]], error: null });
  const pastDrawerMax = api.parseProfileLayoutText("43 45", 1, 2, 2, 1, 43);
  assert.equal(pastDrawerMax.layout, null);
  assert.match(pastDrawerMax.error, /\b45\b.*\b44\b/);
  const repeatedOneBased = api.parseProfileLayoutText("1 1", 1, 2, 2, 1);
  assert.equal(repeatedOneBased.layout, null);
  assert.match(repeatedOneBased.error, /\b1\b/);
  assert.equal(api.parseProfileLayoutText("0\n1", 1, 2, 2).error, "Custom matrix expects 1 row.");
  assert.equal(api.parseProfileLayoutText("0 1 2", 2, 2, 3).error, "Row 1 cannot be wider than 2 columns.");
  assert.equal(api.parseProfileLayoutText("0 a", 1, 2, 2).error, "Custom matrix token \"a\" is not a slot number or \"--\".");
  assert.equal(api.parseProfileLayoutText("0 0", 1, 2, 2).error, "Custom matrix repeats slot 0.");
  assert.equal(api.parseProfileLayoutText("0", 1, 2, 2).error, "Custom matrix must contain exactly 2 visible slot numbers.");
});

test("generated orderings, row building and preview geometry keep their results", () => {
  const api = require(MODEL_PATH);
  assert.deepEqual(api.buildRectangularProfileLayout(2, 3, 5), [[3, 4], [0, 1, 2]]);
  assert.deepEqual(api.buildRectangularProfileLayout(2, 2, 4, "column-major-top"), [[0, 2], [1, 3]]);
  assert.equal(api.detectGeneratedLayoutOrdering([[1, 3], [0, 2]], 2, 2, 4), "column-major-bottom");
  assert.equal(api.detectGeneratedLayoutOrdering([[3, 0], [1, 2]], 2, 2, 4), null);
  assert.equal(api.countSlots([[0, null], [1, "2"]]), 2);
  const saved = [[5]];
  assert.equal(api.buildProfileRows({ slot_layout: saved }), saved);
  assert.deepEqual(api.buildProfileRows({ rows: 1, columns: 2 }), [[0, 1]]);
  assert.deepEqual(api.normalizeProfilePreviewRows([[0], "x", null]), [[0]]);
  assert.deepEqual(api.normalizeProfilePreviewRowGroups({ row_groups: ["2", 0, 1.5, 3] }), [2, 3]);
  assert.equal(api.inferProfilePreviewDriveScale({ face_style: "unifi-drive" }, 8), "3.5");
  assert.equal(api.inferProfilePreviewDriveScale({}, 2), "2.5");
  assert.equal(api.inferProfilePreviewDriveScale(null, 8), "default");
});

test("slot label, size and list text keep their coercion and order", () => {
  const api = require(MODEL_PATH);
  assert.equal(api.slugify("  Front Bays!  "), "front-bays");
  assert.equal(api.slugify("!!!", "view"), "view");
  assert.deepEqual(api.splitDelimitedLines("a, b\nA\r\na"), ["a", "b", "A"]);
  assert.equal(api.serializeDelimitedLines(["a", "", "b"]), "a\nb");
  assert.equal(api.serializeDelimitedLines("a"), "");
  assert.deepEqual(api.parseSlotLabelsText("2 = Two\nx=1\n1:One"), { 1: "One", 2: "Two" });
  assert.deepEqual(api.parseSlotLabelsText("1=Left bay\n2=Right bay", 1), { 0: "Left bay", 1: "Right bay" });
  assert.deepEqual(api.parseSlotLabelsText("0=Ignored\n1=First", 1), { 0: "First" });
  assert.deepEqual(api.parseSlotLabelsText("0=Low\n1=First\n5=High", 1, [0, 1, 2, 3]), { 0: "First" });
  assert.equal(api.describeUnknownSlotLabelBays("0=Low\n1=First", [0, 1, 2, 3], 1), "Bay 0 does not exist in this view (bays are 1 to 4).");
  assert.equal(api.describeUnknownSlotLabelBays("1=First\n5=High\n9=Far", [0, 1, 2, 3], 1), "Bays 5, 9 do not exist in this view (bays are 1 to 4).");
  assert.equal(api.describeUnknownSlotLabelBays("4=Missing", [0, 2], 1), "Bay 4 does not exist in this view (bays run from 1 to 3 with gaps).");
  assert.equal(api.describeUnknownSlotLabelBays("1=First\n2=Second", [0, 1], 1), "");
  assert.equal(api.serializeSlotLabelsText({ 10: "Ten", 2: "Two", "-1": "bad", 3: " " }), "2=Two\n10=Ten");
  assert.equal(api.serializeSlotLabelsText({ 0: "Left bay", 1: "Right bay" }, 1), "1=Left bay\n2=Right bay");
  assert.deepEqual(api.parseSlotSizesText("0=2280\n1=2200\n2:22110"), { 0: "2280", 2: "22110" });
  assert.deepEqual(api.parseSlotSizesText("1=2230\n2=22110\n0=2280", 1), { 0: "2230", 1: "22110" });
  assert.equal(api.serializeSlotSizesText({ 3: "2242", 1: "2230", 2: "9999" }), "1=2230\n3=2242");
  assert.equal(api.serializeSlotSizesText({ 0: "2230", 1: "22110" }, 1), "1=2230\n2=22110");
  assert.deepEqual([...api.ALLOWED_M2_SIZES], ["2230", "2242", "2260", "2280", "22110"]);
});

// The same unreferenced-function sweep admin_reference_count.test.js applies to
// the other admin scripts, with a floor sized for this module.
function stripComments(source) {
  return source.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^\s*\/\/.*$/gm, "");
}

function escapeRegExp(text) {
  return text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function referenceCount(code, name) {
  return (code.match(new RegExp(`(?<![\\w$])${escapeRegExp(name)}(?![\\w$])`, "g")) || []).length;
}

test("the profile model has no unreferenced functions", () => {
  const code = stripComments(fs.readFileSync(MODEL_PATH, "utf8"));
  const names = [...code.matchAll(/^\s*(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(/gm)].map((match) => match[1]);
  const exported = Object.entries(browserModel()).filter(([, value]) => typeof value === "function").map(([name]) => name);
  assert.ok(exported.length > 0, "the profile model must export functions");
  assert.ok(names.length >= exported.length, "the scan must find at least as many functions as are exported");
  assert.deepEqual(exported.filter((name) => !names.includes(name)), [], "the scan must find every exported function");
  const unreferenced = names.filter((name) => referenceCount(code, name) < 2);
  assert.deepEqual(unreferenced, []);
});
