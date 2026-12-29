"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = require("./helpers/main_page_source").mainPageSource();
const FABRIC_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/sas_fabric_view.js"), "utf8");
const TEMPLATE = fs.readFileSync(path.join(ROOT, "app/templates/index.html"), "utf8");
const FABRIC_TEMPLATE = fs.readFileSync(path.join(ROOT, "app/templates/sas_fabric.html"), "utf8");
const STYLE = fs.readFileSync(path.join(ROOT, "app/static/style.css"), "utf8");

function functionSource(source, name) {
  const start = source.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `missing function ${name}`);
  const bodyStart = source.indexOf("{", start);
  let depth = 0;
  for (let index = bodyStart; index < source.length; index += 1) {
    if (source[index] === "{") depth += 1;
    if (source[index] === "}") {
      depth -= 1;
      if (depth === 0) return source.slice(start, index + 1);
    }
  }
  throw new Error(`unterminated function ${name}`);
}

function loadFunctions(source, names, context = {}) {
  const sandbox = { ...context };
  vm.createContext(sandbox);
  vm.runInContext(`${names.map((name) => functionSource(source, name)).join("\n")}\nthis.loaded = { ${names.join(", ")} };`, sandbox);
  return sandbox.loaded;
}

function escapeRegex(value) {
  return String(value).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function cssRule(selector) {
  const match = STYLE.match(new RegExp(`(?:^|\\n)${escapeRegex(selector)}\\s*\\{([\\s\\S]*?)\\}`));
  assert.ok(match, `missing CSS rule ${selector}`);
  return match[1];
}

function cssDeclarationsForSelector(selector) {
  const declarations = [];
  for (const match of STYLE.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    const selectors = match[1].split(",").map((value) => value.trim());
    if (selectors.includes(selector)) declarations.push(match[2]);
  }
  assert.notEqual(declarations.length, 0, `missing CSS selector ${selector}`);
  return declarations.join("\n");
}

test("mapping health separates matched empty unmatched and unknown bays", () => {
  const { summarizeMappingHealth } = loadFunctions(APP_SOURCE, ["slotOccupancy", "summarizeMappingHealth"]);
  // Live slot views always carry `present` (#1218).
  const result = summarizeMappingHealth([
    { slot: 0, state: "healthy", present: true, mapping_source: "api" },
    { slot: 1, state: "identify", present: true, mapping_source: "manual" },
    { slot: 2, state: "fault", present: true, mapping_source: "ssh" },
    { slot: 3, state: "empty", present: false, mapping_source: "empty" },
    { slot: 4, state: "unmapped", present: true, mapping_source: "unknown" },
    { slot: 5, state: "unknown", present: false, mapping_source: "unknown" },
  ], 7);

  assert.deepEqual(
    { populated: result.populated, matched: result.matched, empty: result.empty, unmatched: result.unmatched, unknown: result.unknown },
    { populated: 4, matched: 3, empty: 1, unmatched: 1, unknown: 2 },
  );
  assert.equal(result.total, 7);
  assert.equal(result.headline, "1 disk is not matched to a bay. Click it to assign one.");
  assert.equal(
    summarizeMappingHealth([{ slot: 0, state: "unknown", present: false }], 1).headline,
    "1 bay has an unknown state.",
  );
  assert.equal(
    summarizeMappingHealth([{ slot: 0, state: "healthy", present: true }], 1).headline,
    "The only disk is in a known bay.",
  );
});

test("a second path without a serial number is no missing disk", () => {
  const { summarizeMappingHealth } = loadFunctions(APP_SOURCE, ["slotOccupancy", "summarizeMappingHealth"]);
  // What the server sends for it: the LUN ID in place of the serial number, and no assignment_readings.
  const slots = [
    { slot: 0, state: "healthy", present: true, serial: "synthetic-lun", device_name: "sdz", raw_status: {} },
    { slot: 1, state: "healthy", present: true, serial: "SER-B", device_name: "sdb", raw_status: {} },
  ];
  assert.equal(summarizeMappingHealth(slots, 2, { duplicate_disk_view_count: 0 }).headline, "All 2 disks are in known bays.");
});

test("mapping health reports all matched and names the bay sources in plain words", () => {
  const { summarizeMappingHealth, mappingHealthSourceNote, mappingSourceLabel } = loadFunctions(
    APP_SOURCE,
    ["slotOccupancy", "summarizeMappingHealth", "mappingHealthSourceNote", "mappingSourceLabel", "platformMappingSourceLabel"],
  );
  const slots = [
    { slot: 0, state: "healthy", present: true, mapping_source: "api" },
    { slot: 1, state: "healthy", present: true, mapping_source: "manual" },
    { slot: 2, state: "empty", present: false, mapping_source: "empty" },
  ];
  assert.equal(summarizeMappingHealth(slots, 3).headline, "All 2 disks are in known bays.");
  // Disks in another shelf or without a bay are normal on a healthy system.
  const elsewhere = { duplicate_disk_view_count: 0, unplaced_disk_count: 12 };
  assert.deepEqual(summarizeMappingHealth(slots, 3, elsewhere), summarizeMappingHealth(slots, 3));
  const disputed = [
    { ...slots[0], serial: "SER-B", raw_status: { assignment_readings: { serials: ["ser_a", "SER-B"] } } },
    { ...slots[1], serial: "SER-B" },
  ];
  const duplicate = summarizeMappingHealth(disputed, 2, { duplicate_disk_view_count: 1, unplaced_disk_count: 1 });
  assert.equal(duplicate.tone, "warning");
  assert.match(duplicate.headline, /^One disk is shown more than once\. One disk that a bay reports is not shown\./);
  assert.equal(mappingHealthSourceNote(slots), "Bay positions come from: TrueNAS API, saved assignment.");
  assert.equal(mappingHealthSourceNote([{ slot: 0, state: "unknown", mapping_source: "unknown" }]), "Bay positions: source unknown.");
  assert.doesNotMatch(mappingHealthSourceNote(slots), /evidence|snapshot:/i);
});

test("mapping health warns in yellow when a partial read still shows disks (#2070)", () => {
  const twoDisks = [
    { slot: 0, state: "healthy", present: true, mapping_source: "proxmox-api" },
    { slot: 1, state: "healthy", present: true, mapping_source: "proxmox-api" },
  ];
  const oneDisk = [twoDisks[0]];
  const summaryEl = { textContent: "", dataset: {} };
  const state = { snapshot: null, snapshotMode: false, storageViewsOutdated: false, reportedHealth: null, heatmap: { enabled: false } };
  const { renderSummary } = loadFunctions(
    APP_SOURCE,
    ["slotOccupancy", "mappingHealthScope", "unreadDisksText", "summarizeMappingHealth", "renderSummary"],
    {
      state,
      summaryDiskCount: {}, summaryPoolCount: {}, summaryEnclosureCount: {}, summaryEnclosureSource: null,
      summaryMappedSlotCount: {}, summaryManualMappingCount: {}, summarySshSlotHintCount: {},
      mappingHealthSummary: summaryEl, mappingHealthEvidence: null,
      getSelectedStorageViewRuntime: () => null,
      setTextIfChanged(el, text) { el.textContent = text; },
      renderCapabilities() {},
    },
  );

  const ok = { enabled: true, ok: true };
  const failed = { enabled: true, ok: false };
  const show = (snapshot, slots) => {
    state.snapshot = { selected_enclosure_label: "Node A", slots, layout_slot_count: slots.length, summary: {}, ...snapshot };
    renderSummary();
    return [summaryEl.dataset.tone, summaryEl.textContent];
  };
  // A failed source alone doesn't say that a disk is missing here: another one may list every bay,
  // or the page still shows an earlier complete read. The sources and the stale notice say what failed.
  for (const snapshot of [
    { selected_system_platform: "proxmox", sources: { api: ok }, platform_context: { topology_complete: true, disk_census: "observed" } },
    { selected_system_platform: "proxmox", sources: { api: failed }, platform_context: { disk_census: "observed" }, stale_notice: "x" },
    { selected_system_platform: "scale", sources: { api: ok, ssh: { ...failed, required_ok: false } } },
    { selected_system_platform: "core", sources: { api: failed, ssh: ok } },
    { selected_system_platform: "esxi", sources: { ssh: failed, bmc: ok } },
    { selected_system_platform: "quantastor", sources: { api: ok }, platform_context: { topology_complete: false } }, // no pool yet
  ]) {
    assert.deepEqual(show(snapshot, twoDisks), ["ok", "Node A: All 2 disks are in known bays."]);
    assert.deepEqual(show(snapshot, oneDisk), ["ok", "Node A: The only disk is in a known bay."]);
  }
  for (const snapshot of [
    { selected_system_platform: "proxmox", sources: { api: failed }, platform_context: { topology_complete: false, disk_census: "partial" } },
    { selected_system_platform: "quantastor", sources: { api: { ...failed, required_ok: true } }, platform_context: { bays_unread: true } },
  ]) {
    assert.deepEqual(show(snapshot, twoDisks), ["warning", "Node A: 2 disks are in known bays. This read was partial, so some disks may be missing."]);
    assert.deepEqual(show(snapshot, oneDisk), ["warning", "Node A: 1 disk is in a known bay. This read was partial, so some disks may be missing."]);
  }
});

test("mapping source tokens are shown as plain labels in the bay details", () => {
  const { mappingSourceLabel } = loadFunctions(APP_SOURCE, ["mappingSourceLabel", "platformMappingSourceLabel"]);
  assert.equal(mappingSourceLabel("inventory_candidate"), "inventory match");
  assert.equal(mappingSourceLabel("scale_sg_ses"), "SSH (SES)");
  assert.equal(mappingSourceLabel("snapshot_slot"), "saved snapshot");
  assert.equal(mappingSourceLabel("live-derived-core-demo"), "demo data");
  assert.equal(mappingSourceLabel("manual"), "saved assignment");
  assert.equal(mappingSourceLabel(""), "n/a");
  assert.equal(mappingSourceLabel("some_future_source"), "some future source");
  assert.match(APP_SOURCE, /kvRow(?:IfMeaningful)?\("Bay reported by", mappingSourceLabel\(slot\.mapping_source, currentPlatform\(\)\)\)/);
  assert.doesNotMatch(APP_SOURCE, /kvRow\("Mapping", slot\.mapping_source\)/);
});

test("mapping health scope follows the selected saved view", () => {
  const { mappingHealthScope, summarizeMappingHealth } = loadFunctions(
    APP_SOURCE,
    ["slotOccupancy", "mappingHealthScope", "summarizeMappingHealth"],
  );
  const scope = mappingHealthScope(
    {
      slots: [{ slot: 0, state: "healthy", mapping_source: "api" }],
      layout_slot_count: 1,
      last_updated: "2026-08-30T12:00:00Z",
    },
    {
      label: "Saved shelf",
      slot_count: 3,
      slots: [
        { slot_index: 0, state: "matched", occupied: true, source: "inventory_candidate" },
        { slot_index: 1, state: "unmapped", occupied: true, source: "inventory_candidate" },
        { slot_index: 2, state: "empty", occupied: false, source: "placeholder" },
      ],
    },
  );

  assert.equal(scope.label, "Saved shelf");
  assert.equal(scope.layoutSlotCount, 3);
  const health = summarizeMappingHealth(scope.slots, scope.layoutSlotCount);
  assert.deepEqual(
    {
      matched: health.matched,
      empty: health.empty,
      unmatched: health.unmatched,
      unknown: health.unknown,
      populated: health.populated,
      total: health.total,
      headline: health.headline,
    },
    {
      matched: 1,
      empty: 1,
      unmatched: 1,
      unknown: 0,
      populated: 2,
      total: 3,
      headline: "1 disk is not matched to a bay. Click it to assign one.",
    },
  );
  assert.equal(scope.slots[0].mapping_source, "inventory_candidate");
});

test("main template exposes mapping health without a live region and keeps the status line polite", () => {
  const healthSummary = TEMPLATE.split("\n").find((line) => line.includes('id="mapping-health-summary"'));
  assert.ok(healthSummary, "mapping health summary must exist");
  assert.doesNotMatch(healthSummary, /aria-live|role="status"/);
  assert.match(TEMPLATE, /id="mapping-health-evidence"/);
  assert.match(TEMPLATE, /id="status-text"[^>]*role="status"[^>]*aria-live="polite"/);
  assert.match(FABRIC_TEMPLATE, /id="fabric-status-text"[^>]*role="status"[^>]*aria-live="polite"/);
});

test("slot states have glyph legends and patterned high-contrast cues", () => {
  for (const [state, glyph] of Object.entries({ healthy: "✓", empty: "○", identify: "◎", fault: "!", unknown: "?", unmapped: "◇" })) {
    assert.match(TEMPLATE, new RegExp(`swatch ${state}[^>]*>${escapeRegex(glyph)}<`));
    assert.match(STYLE, new RegExp(`\\.slot-tile\\.state-${state}::after[\\s\\S]*content:\\s*"${escapeRegex(glyph)}"`));
  }
  assert.match(STYLE, /@media\s*\(forced-colors:\s*active\)/);
  assert.match(STYLE, /repeating-linear-gradient/);
});

test("selection and topology rings leave every bay's state chip in place", () => {
  // #925: ::after is the state chip on every bay. The rings are the tile's
  // outline, set through custom properties so :focus-visible still wins.
  for (const [ring, color] of Object.entries({
    selected: "91, 183, 255",
    "peer-highlight": "76, 216, 164",
    "fabric-highlight": "85, 214, 235",
  })) {
    assert.doesNotMatch(STYLE, new RegExp(`\\.${ring}::after`), `${ring} must not redraw the chip as a ring`);
    const rule = cssDeclarationsForSelector(`.slot-tile.${ring}`);
    assert.match(rule, new RegExp(`--bay-ring-color:\\s*rgba\\(${escapeRegex(color)},`), ring);
    assert.match(rule, /--bay-ring-width:\s*[12]px;/, ring);
  }
  const tile = cssRule(".slot-tile");
  assert.match(tile, /outline:\s*var\(--bay-ring-width, 0px\) solid var\(--bay-ring-color, transparent\);/);
  assert.match(tile, /outline-offset:\s*var\(--bay-ring-offset, -5px\);/);
  assert.match(cssRule(".slot-tile:focus-visible"), /outline:\s*3px solid var\(--selected\);/);
  assert.doesNotMatch(STYLE, /:not\(\.selected, \.peer-highlight, \.fabric-highlight\)/);
});

test("drawer faces floor tray widths and own horizontal scrolling", () => {
  const shell = cssRule('.chassis-shell[data-face-style="drawer"]');
  assert.match(shell, /overflow-x:\s*auto;/);
  assert.match(shell, /--slot-bay-aspect:\s*0\.46\s*\/\s*1;/);

  const group = cssRule('.chassis-shell[data-face-style="drawer"] .row-group');
  assert.match(group, /minmax\(72px,\s*1fr\)/);
});

test("legacy chassis faces floor slot widths and own horizontal scrolling", () => {
  for (const [face, minimum] of Object.entries({
    generic: "72px",
    "front-drive": "72px",
    "rear-drive": "72px",
    "top-loader": "58px",
  })) {
    const shellSelector = `.chassis-shell[data-face-style="${face}"]`;
    const shell = cssDeclarationsForSelector(shellSelector);
    const group = cssDeclarationsForSelector(`${shellSelector} .row-group`);
    assert.match(shell, /overflow-x:\s*auto;/);
    assert.match(shell, new RegExp(`--slot-track-min-width:\\s*${escapeRegex(minimum)};`));
    assert.match(group, /minmax\(var\(--slot-track-min-width\),\s*1fr\)/);
  }

  assert.match(cssRule(".enclosure-face"), /overflow-x:\s*hidden;/);
});

test("diagnostic evidence starts collapsed behind an operator summary", () => {
  const source = functionSource(FABRIC_SOURCE, "renderDiagnosticEvidencePanel");
  assert.match(source, /<details class="fabric-diagnostic-evidence/);
  assert.match(source, /<summary>/);
  assert.match(source, /Fault Evidence/);
  assert.doesNotMatch(source, /<div class="fabric-diagnostic-evidence impact-/);
});

test("Fabric modes retain simpler pressed-button toolbar semantics", () => {
  assert.match(FABRIC_TEMPLATE, /class="fabric-mode-tabs" role="group" aria-label="Storage Fabric map mode"/);
  assert.equal((FABRIC_TEMPLATE.match(/data-fabric-mode=/g) || []).length, 5);
  assert.equal((FABRIC_TEMPLATE.match(/aria-pressed=/g) || []).length, 5);
  assert.doesNotMatch(FABRIC_TEMPLATE, /role="tab(list)?"/);
});

test("heat-map metric names match the wiki and the score context explains itself", () => {
  const definitions = functionSource(APP_SOURCE, "heatmapMetricDefinitions");
  assert.match(definitions, /label:\s*"Attention Score"/);
  assert.match(definitions, /label:\s*"Temperature"/);
  assert.match(definitions, /label:\s*"Temperature vs View Average"/);
  assert.doesNotMatch(definitions, /Derived Attention Score|Temperature \(C\)/);
  assert.match(TEMPLATE, /id="heatmap-metric-context"/);
  assert.doesNotMatch(TEMPLATE, /id="heatmap-metric-context"[^>]*aria-live/);
  const { heatmapMetricContextText } = loadFunctions(APP_SOURCE, ["heatmapMetricContextText"]);
  assert.equal(
    heatmapMetricContextText("attention_score"),
    "Score 0-100: hotter than its neighbours, SMART errors, and heavy writes all add points. Hover a bay to see why.",
  );
  assert.equal(heatmapMetricContextText("bytes_read"), "");
  // #1103: the temperature colours now use those thresholds, so the context
  // says so instead of asking the operator to apply them by hand.
  assert.match(APP_SOURCE, /Colours use the drive's SMART thresholds when reported, else the defaults in the legend\./);
});
