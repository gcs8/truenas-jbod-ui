"use strict";

// #2015: the numbers the layout editor shows are the numbers the main page
// prints after Save. Runs the real admin.js declarations and event bindings.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const source = ["admin_profile_model.js", "admin_elements.js", "admin.js"].map((file) => fs.readFileSync(path.resolve(__dirname, "../../admin_service/static", file), "utf8")).join("\n");
const declarations = `${source.slice(0, source.indexOf("\n  if (elements.backupExportStopToggle)"))}
  globalThis.api = { state, bindEvents, renderStorageViews, flushStorageViewRender }; })();`;

const layout = (id, slot_layout, slot_number_base = null) => ({
  id, label: id, is_custom: true, face_style: "front-drive", row_groups: [], slot_layout, slot_number_base,
  rows: slot_layout.length, columns: slot_layout[0].length, slot_count: slot_layout.flat().filter(Number.isInteger).length,
});
const PROFILES = [layout("zero", [[0, 1, 2, 3]], 0), layout("one", [[0, 1, 2, 3]], 1), layout("shifted", [[1, 2, 3, 4]], 0),
  layout("inherits", [[2, 3], [0, 1]]), layout("drawer", [[44, 45], [42, 43]], 1), layout("five", [[0, 1, 2]], 5),
  layout("swapped", [[1, 0]], 0), layout("pair", [[0, 1]], 1), { ...layout("by-hand", [[0, 1, 2, 3]], 1), manual_mapping_only: true }];

function page({ siteFirstBay = 0, view = null } = {}) {
  const nodes = new Map(), bodies = [];
  const node = (id) => {
    if (!nodes.has(id)) {
      const listeners = {}, classes = new Set();
      nodes.set(id, { value: "", options: [], textContent: "", innerHTML: "", dataset: {}, style: { setProperty() {}, removeProperty() {} }, classes,
        classList: { add: (name) => classes.add(name), remove: (name) => classes.delete(name), toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)) },
        addEventListener: (name, run) => { (listeners[name] ||= []).push(run); },
        fire: (name, event = {}) => (listeners[name] || []).forEach((run) => run({ target: nodes.get(id), ...event })),
        matches: () => false, closest: () => null, setAttribute() {},
        querySelectorAll: () => (id === "setup-storage-view-editor" ? ["profile", "slot-labels", "slot-sizes"].map((name) => node(`setup-storage-view-${name}`)) : []) });
    }
    return nodes.get(id);
  };
  const context = vm.createContext({ URLSearchParams, AbortController, console, setTimeout: () => 0, clearTimeout() {},
    requestAnimationFrame: () => 1, cancelAnimationFrame() {},
    document: { getElementById: node, querySelector: () => null, querySelectorAll: () => [] },
    window: { addEventListener() {}, location: { search: "" }, ADMIN_BOOTSTRAP: { profiles: PROFILES, layout_slot_number_base: siteFirstBay,
      storage_view_templates: [{ id: "ses-auto", kind: "ses_enclosure" }, { id: "m2", kind: "nvme_carrier", rows: 1, columns: 2, slot_count: 2 }] } },
    fetch: (url, options) => { bodies.push(JSON.parse(options.body)); return new Promise(() => {}); } });
  vm.runInContext(declarations, context, { filename: "admin.js" });
  const { state, bindEvents, renderStorageViews, flushStorageViewRender } = context.api;
  bindEvents();
  const set = (id, value) => { node(id).value = value; node(id).fire("input"); node(id).fire("change"); };
  const act = {
    card: (id) => node("profile-catalog").fire("click", { target: { closest: () => ({ dataset: { profileId: id } }) } }),
    load: (id) => { act.card(id); node("profile-builder-load-button").fire("click"); },
    reset: () => node("profile-builder-reset-button").fire("click"),
    typed: () => set("profile-builder-ordering", "custom-layout"),
    keys: (id) => [...id].forEach((_, index) => set("profile-builder-id", id.slice(0, index + 1))),
    first: (number) => set("profile-builder-slot-number-base", number),
  };
  if (view) {
    state.storageViews = [{ id: "view", label: "view", render: {}, binding: {}, ...view }];
    renderStorageViews();
    flushStorageViewRender();
    node("setup-storage-view-template-select").value = view.template_id;
    node("setup-storage-view-profile").value = view.profile_id || "";
  }
  const run = (steps) => steps.forEach(([name, value]) => (act[name] ? act[name](value) : set(`profile-builder-${name}`, value)));
  return { node, run, set, bodies, state, renderStorageViews, paint: flushStorageViewRender,
    cells: () => [...node("profile-builder-preview-grid").innerHTML.matchAll(/cell">(-?\d+)</g)].map((match) => Number(match[1])) };
}

// What the main page prints: ProfileBuilderService.save_profile's own choice of first bay number.
function printedAfterSave(body, siteFirstBay) {
  const savedId = body.id.toLowerCase().replace(/^_+|_+$/g, "");
  const stored = PROFILES.find(({ id }) => id === savedId) || PROFILES.find(({ id }) => id === body.source_profile_id);
  const first = "slot_number_base" in body ? body.slot_number_base : stored.slot_number_base;
  return (body.slot_layout || stored.slot_layout).flat().filter(Number.isInteger).map((slot) => slot + (first ?? siteFirstBay));
}

const form = (id, columns) => [["id", id], ["label", id], ["columns", columns], ["slot-count", columns]];
for (const [name, steps, printed, sent] of [
  ["another card while editing", [["load", "shifted"], ["typed"], ["card", "one"]], [1, 2, 3, 4]],
  ["a copy after clicking another card", [["load", "shifted"], ["id", "new"], ["typed"], ["card", "one"]], [1, 2, 3, 4]],
  ["an ID typed through an existing one", [["load", "shifted"], ["typed"], ["keys", "one-b"]], [1, 2, 3, 4]],
  ["saving over a layout that counts differently", [["load", "zero"], ["id", " One_ "]], [0, 1, 2, 3], 0],
  ["a drawer that loses a bay", [["load", "drawer"], ["typed"], ["slot-count", 3], ["layout-text", "45 --\n43 44"]], [45, 43, 44]],
  ["a layout without its own number", [["load", "inherits"], ["summary", "edited"]], [4, 5, 2, 3]],
  ["a copy made without Load", [["load", "zero"], ["reset"], ["card", "one"], ...form("new", 4)], [1, 2, 3, 4]],
  ["typing without Load, then another card", [["card", "one"], ...form("new", 4), ["typed"], ["card", "zero"]], [1, 2, 3, 4], 1],
  ["another first bay number", [["load", "five"], ["typed"], ["first", "98"]], [98, 99, 100], 98],
  ["there and back", [["load", "five"], ["typed"], ["first", "98"], ["first", ""], ["first", "5"]], [5, 6, 7]],
]) {
  test(`the layout editor saves the numbers it shows: ${name}`, () => {
    const p = page({ siteFirstBay: 2 });
    p.run(steps);
    assert.deepEqual(p.cells(), printed);
    p.node("profile-builder-save-button").fire("click");
    assert.equal(p.bodies.length, 1, p.node("profile-builder-result").textContent);
    assert.equal(p.bodies[0].slot_number_base, sent, "sent only when the server would take another one");
    assert.deepEqual(printedAfterSave(p.bodies[0], 2), printed);
  });
}

test("a number past the last bay is saved with a notice, one below the first bay is refused", () => {
  const p = page();
  const note = p.node("profile-builder-layout-note");
  p.run([["load", "zero"], ["typed"], ["layout-text", "1 2 3 4"]]);
  assert.match(note.textContent, /highest bay is 4, but 4 bays counted from 0 end at 3/);
  assert.equal(note.classes.has("hidden"), false);
  p.node("profile-builder-save-button").fire("click");
  assert.deepEqual(p.bodies[0].slot_layout, [[1, 2, 3, 4]]);
  p.run([["load", "one"], ["typed"], ["layout-text", "0 1 2 3"]]);
  assert.equal(note.classes.has("hidden"), true);
  p.node("profile-builder-save-button").fire("click");
  assert.equal(p.bodies.length, 1);
  assert.match(p.node("profile-builder-result").textContent, /Bay 0 is below the first bay number \(1\)\. Set First bay number/);
});

test("the source layout saved over one of the same size keeps that layout and its first bay number", () => {
  for (const [steps, printed, sent] of [
    [[["load", "swapped"], ["id", "pair"]], [1, 2]],
    [[["load", "swapped"], ["card", "pair"]], [1, 0]],
    [[["load", "swapped"], ["id", "pair"], ["first", "5"]], [5, 6], 5],
  ]) {
    const p = page();
    p.run(steps);
    assert.deepEqual(p.cells(), printed);
    p.node("profile-builder-save-button").fire("click");
    assert.equal(p.bodies[0].slot_layout, null);
    assert.equal(p.bodies[0].slot_number_base, sent);
    assert.deepEqual(printedAfterSave(p.bodies[0], 0), printed);
  }
});

const NAMES = "setup-storage-view-slot-labels", SIZES = "setup-storage-view-slot-sizes", NOTE = "setup-storage-view-bays-note";
test("bay names and M.2 sizes use the printed numbers and stay on their bay", () => {
  const saved = (p) => JSON.parse(JSON.stringify(p.state.storageViews[0].layout_overrides));
  const chassis = page({ view: { kind: "ses_enclosure", template_id: "ses-auto", profile_id: "one", layout_overrides: { slot_labels: { 0: "Left", 9: "Old" } } } });
  assert.equal(chassis.node(NAMES).value, "1=Left\n10=Old");
  assert.match(chassis.node(NOTE).textContent, /not shown.*: 10\.$/);
  assert.match(chassis.node("setup-storage-view-preview-grid").innerHTML, />Left<[^]*slot 1<[^]*>02</);
  // Two edits before the next paint: the typed lines keep the numbers they were written with.
  chassis.set("setup-storage-view-profile", "five");
  chassis.set(NAMES, "1=Left\n2=Next");
  assert.deepEqual(saved(chassis).slot_labels, { 0: "Left", 1: "Next" });
  chassis.set(NAMES, `${chassis.node(NAMES).value}\n4=Low`);
  chassis.paint();
  assert.equal(chassis.node(NAMES).value, "4=Low\n5=Left\n6=Next");
  assert.match(chassis.node(NOTE).textContent, /start at 5, so this can't be saved: 4\. Change the line/);

  const guessed = page({ view: { kind: "ses_enclosure", template_id: "ses-auto", profile_id: "", layout_overrides: { slot_labels: { 70: "Real" } } } });
  guessed.set(NAMES, `${guessed.node(NAMES).value}\n71=New`);
  assert.deepEqual(saved(guessed).slot_labels, { 70: "Real", 71: "New" });
  guessed.paint();
  assert.equal(guessed.node(NOTE).textContent, "");

  const card = page({ view: { kind: "nvme_carrier", template_id: "m2", layout_overrides: { slot_sizes: { 1: "2242" } } } });
  assert.equal(card.node(SIZES).value, "2=2242");
  card.set(SIZES, "1=2230\n2=22110");
  assert.deepEqual(saved(card).slot_sizes, { 0: "2230", 1: "22110" });
});

test("a saved chassis view prints the numbers of the live shelf behind it (#2061)", () => {
  // The main page draws the live shelf's bays, whatever layout the view has.
  const view = { kind: "ses_enclosure", template_id: "ses-auto", profile_id: "zero", layout_overrides: { slot_labels: { 1: "Second" } } };
  const printed = (live, { siteFirstBay = 0, profile_id = "zero" } = {}) => {
    const p = page({ siteFirstBay, view: { ...view, profile_id } });
    p.set(NAMES, `${p.node(NAMES).value}\n${Number(p.node(NAMES).value.split("=")[0]) + 1}=Third`);
    p.state.systems = [{ id: "nas" }];
    p.state.loadedSystemId = p.state.liveEnclosuresSystemId = p.node("setup-system-id").value = "nas";
    p.state.liveEnclosures = live.map((profile, index) => (profile === "virtual"
      ? { id: "virtual-system:nas" } : { id: `shelf-${index}`, profile_id: profile }));
    p.renderStorageViews();
    p.paint();
    // Names stay on their bay when the shelf's number arrives.
    assert.deepEqual(JSON.parse(JSON.stringify(p.state.storageViews[0].layout_overrides.slot_labels)), { 1: "Second", 2: "Third" });
    const html = p.node("setup-storage-view-preview-grid").innerHTML;
    const first = Number(p.node(NAMES).value.split("=")[0]) - 1;
    assert.match(html, new RegExp(`slot-label">${String(first).padStart(2, "0")}<[^]*slot ${first}<[^]*>Second<[^]*slot ${first + 1}<`));
    return first;
  };
  assert.equal(printed([]), 0, "no shelf known: the view's own layout");
  assert.equal(printed(["one"]), 1);
  assert.equal(printed(["virtual", "one"]), 1);
  assert.equal(printed(["runtime-shelf"], { siteFirstBay: 1 }), 1, "a shelf without a layout follows the site-wide setting");
  assert.equal(printed(["inherits"], { profile_id: "one" }), 0);
  assert.equal(printed(["one", "zero"]), 0, "shelves that count differently: the view's own layout");
  assert.equal(printed(["zero"], { profile_id: "by-hand" }), 1, "bays assigned by hand don't follow the shelf");
});

test("the preview names saved drives in the page's order: serials, addresses, names (#2074)", () => {
  const shown = (binding) => {
    const p = page({ view: { kind: "nvme_carrier", template_id: "m2", binding } });
    p.renderStorageViews();
    p.paint();
    const html = p.node("setup-storage-view-preview-grid").innerHTML;
    return [...html.matchAll(/storage-view-binding-summary">([^<]*)</g)].map((match) => match[1]);
  };
  const saved = { serials: ["SER-B"], pcie_addresses: ["ADDR-B", "ADDR-A"], device_names: ["name-b", "name-a"] };
  for (const mode of ["auto", "serial", "hybrid", "pool"]) {
    assert.deepEqual(shown({ ...saved, mode, pool_names: ["fast"] }), ["SER-B", "ADDR-A"], mode);
  }
  assert.deepEqual(shown({ mode: "pool", device_names: ["name-b", "name-a"] }), ["name-b", "name-a"]);
});
