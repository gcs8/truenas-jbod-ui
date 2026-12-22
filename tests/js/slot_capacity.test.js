"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const vm = require("node:vm");

const source = require("./helpers/main_page_source").mainPageSource();
const descriptor = "SANITIZED-DESCRIPTOR 4T";
const unknown = {
  slot: 0, slot_index: 0, slot_label: "00", present: true, occupied: true,
  state: "unknown", size_bytes: null, size_human: null,
  raw_status: { reported_size: descriptor },
};

function functionSource(name) {
  const match = source.match(new RegExp(`  function ${name}\\([^]*?\\n  }`));
  assert.ok(match, `${name} exists`);
  return match[0];
}

function load(names, overrides = {}) {
  const code = names.map(functionSource).join("\n");
  const sandbox = {};
  // Unrelated panel effects and SMART formatters do not affect the capacity rows.
  for (const [, name] of code.matchAll(/\b([a-z]\w*)\(/g)) sandbox[name] = () => "";
  Object.assign(sandbox, {
    escapeHtml: (value) => String(value ?? "").replaceAll("<", "&lt;"),
    stateLabel: (slot) => slot.state,
    slotOccupancy: (slot) => slot.occupied || slot.present ? "present" : "empty",
    ...overrides,
  });
  vm.createContext(sandbox);
  vm.runInContext(`${code}\nthis.api = { ${names.join(", ")} };`, sandbox);
  return sandbox.api;
}

function detailHarness(storageSlot = null, snapshotMode = false, grant) {
  const node = () => ({ classList: { add() {}, remove() {}, toggle() {} },
    innerHTML: "", querySelector() { return null; } });
  const grid = node();
  const ledGroup = node();
  const ledButtons = ["IDENTIFY", "CLEAR"].map(ledAction => ({dataset: {ledAction}}));
  const view = storageSlot ? { id: "synthetic-view", label: "Synthetic view" } : null;
  const names = ["bootstrapWriteReason", "ledBootstrapWriteReason", "mappingClearOnly", "renderLiveSlotDetail", "renderDetail", "kvRow", "kvRowIfMeaningful", "isEmptyBay"];
  const api = load(names, {
    state: { snapshotMode, snapshot: { selected_system_id: "a", capabilities: { write_rules_installed: grant } }, selectedSystemId: "a", selectedSlot: 0, history: { panelOpen: false } },
    detailEmpty: node(), detailContent: node(), detailSecondary: node(), detailLedControls: ledGroup,
    detailSlotTitle: node(), detailStatePill: node(), detailKvGrid: grid, ledButtons,
    mappingEmpty: node(), mappingForm: node(),
    getSelectedStorageViewRuntime: () => view,
    getSelectedStorageViewRuntimeSlot: () => storageSlot,
    getLiveBackedStorageViewSlot: () => null,
    getSlotById: () => unknown,
    currentPlatform: () => "core",
  });
  return { api, grid, ledGroup, ledButtons };
}

test("only sudo locate-on controls require the bootstrap grant", () => {
  for (const grant of [undefined, { status: "unavailable", summary: "Read-only. Rerun bootstrap." }, { status: "available" }]) {
    for (const backend of ["ssh", "scale_sg_ses", "quantastor_sg_ses", "api", "unifi_fault", "supermicro_bmc"]) {
      const { api, ledGroup, ledButtons: [on, off] } = detailHarness(null, false, grant);
      api.renderLiveSlotDetail({ ...unknown, led_supported: true, led_backend: backend });
      const needsGrant = ["ssh", "scale_sg_ses", "quantastor_sg_ses"].includes(backend);
      assert.ok(!ledGroup.disabled, "the fieldset must not block off-only cleanup");
      assert.equal(off.disabled, false);
      assert.equal(on.disabled, needsGrant && grant?.status !== "available");
      if (on.disabled) assert.match(on.title, /bootstrap/i);
    }
  }
});

test("disputes and corrected assignments leave only the original light's off action available", () => {
  const { api, ledGroup, ledButtons: [on, off] } = detailHarness();
  let hidden;
  ledGroup.classList.toggle = (name, value) => { if (name === "hidden") hidden = value; };
  for (const flag of ["mapping_disputed", "mapping_displaced", "mapping_override"]) {
    api.renderLiveSlotDetail({ ...unknown, raw_status: { [flag]: true }, led_supported: false, led_backend: "api" });
    assert.deepEqual([hidden, on.disabled, off.disabled], [false, true, false], flag);
  }
});

function row(html, label) {
  return html.match(new RegExp(`<div class="kv-label">${label}</div>\\s*<div class="kv-value"[^>]*>([^<]*)`))?.[1];
}

for (const snapshotMode of [false, true]) {
  test(`Slot Details explicitly reports unread size, offline=${snapshotMode}`, () => {
    const { api, grid } = detailHarness(null, snapshotMode);
    api.renderLiveSlotDetail(unknown);
    assert.equal(row(grid.innerHTML, "Size"), "not read yet");
    assert.equal(row(grid.innerHTML, "Enclosure descriptor"), descriptor);
  });

  test(`storage-view detail explicitly reports unread capacity, offline=${snapshotMode}`, () => {
    const { api, grid } = detailHarness(unknown, snapshotMode);
    api.renderDetail();
    assert.equal(row(grid.innerHTML, "Capacity"), "not read yet");
    assert.doesNotMatch(grid.innerHTML, /SANITIZED-DESCRIPTOR/);
  });
}

test("a real capacity is preserved in both detail paths", () => {
  const known = { ...unknown, size_bytes: 4_000_000_000_000, size_human: "3.6 TiB (4.0 TB)" };
  const live = detailHarness();
  live.api.renderLiveSlotDetail(known);
  assert.equal(row(live.grid.innerHTML, "Size"), known.size_human);
  const storage = detailHarness(known);
  storage.api.renderDetail();
  assert.equal(row(storage.grid.innerHTML, "Capacity"), known.size_human);
});

test("main bay tile and heat-map tooltip never use the enclosure descriptor as a size", () => {
  const api = load(["buildLiveSlotTileMarkup", "liveSlotSecondaryLabel", "heatmapTooltipLines"], {
    slotPrimaryLabel: () => "Disk present",
  });
  assert.doesNotMatch(api.buildLiveSlotTileMarkup(unknown), /SANITIZED-DESCRIPTOR|4T/);
  const tooltip = api.heatmapTooltipLines("0", {
    definition: { label: "Temperature", format: () => "not read" },
    values: new Map([["0", { value: null }]]),
  });
  assert.doesNotMatch(tooltip.join(" "), /SANITIZED-DESCRIPTOR|4T/);
});

test("embedded boot-media cards show unread capacity instead of omitting it", () => {
  const api = load(["buildEmbeddedBootMediaRuntimeTileMarkup"]);
  assert.match(api.buildEmbeddedBootMediaRuntimeTileMarkup(unknown), /not read yet/);
  assert.doesNotMatch(api.buildEmbeddedBootMediaRuntimeTileMarkup(unknown), /SANITIZED-DESCRIPTOR/);
});
