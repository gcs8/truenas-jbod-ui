"use strict";

// The UniFi NVR faces (#1068): per-model decoration (touchscreen, ports,
// vents, print, reset) is drawn around the bays, never as a bay. Only bays are
// buttons with data-slot; the decoration cannot be clicked, focused, counted,
// searched or exported, and slot indices keep their layout positions.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/app.js"), "utf8");
const STYLE_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/style.css"), "utf8");

function functionSource(name) {
  const start = APP_SOURCE.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `function ${name} must exist`);
  const parametersEnd = APP_SOURCE.indexOf(")", start);
  const bodyStart = APP_SOURCE.indexOf("{", parametersEnd);
  let depth = 0;
  let quote = null;
  let lineComment = false;
  let blockComment = false;
  for (let index = bodyStart; index < APP_SOURCE.length; index += 1) {
    const character = APP_SOURCE[index];
    const next = APP_SOURCE[index + 1];
    if (lineComment) {
      lineComment = character !== "\n";
      continue;
    }
    if (blockComment) {
      if (character === "*" && next === "/") {
        blockComment = false;
        index += 1;
      }
      continue;
    }
    if (quote) {
      if (character === "\\") index += 1;
      else if (character === quote) quote = null;
      continue;
    }
    if (character === "/" && next === "/") {
      lineComment = true;
      index += 1;
      continue;
    }
    if (character === "/" && next === "*") {
      blockComment = true;
      index += 1;
      continue;
    }
    if (character === "'" || character === '"' || character === "`") {
      quote = character;
      continue;
    }
    if (character === "{") depth += 1;
    else if (character === "}") {
      depth -= 1;
      if (depth === 0) return APP_SOURCE.slice(start, index + 1);
    }
  }
  assert.fail(`function ${name} must have a complete body`);
}

const FUNCTIONS = [
  "escapeHtml",
  "getSlotById",
  "formatSlotLabel",
  "countLayoutSlots",
  "normalizeLayoutRows",
  "normalizeGeometryRowGroups",
  "normalizeDriveScaleCandidate",
  "inferDominantDriveScale",
  "inferChassisLayoutMode",
  "buildChassisGeometry",
  "splitRowIntoGroups",
  "rowGroupBreakpoints",
  "flatGroupedColumnTemplate",
  "rowGroupingMetrics",
  "groupColumnTemplate",
  "buildLayoutGridRows",
  "unifiFaceVariantSpec",
  "unifiFaceColumnLabels",
  "buildUnifiFaceBand",
  "buildUnifiFaceRowStrip",
  "buildUnifiFaceRackHandle",
  "buildUnifiFaceDecor",
  "renderUnifiFaceRows",
  "renderChassisRows",
];

function fakeElement(tagName) {
  const attributes = new Map();
  const element = {
    tagName: String(tagName).toUpperCase(),
    className: "",
    innerHTML: "",
    children: [],
    dataset: {},
    style: { setProperty() {} },
    setAttribute(name, value) {
      attributes.set(name, String(value));
    },
    getAttribute(name) {
      return attributes.has(name) ? attributes.get(name) : null;
    },
    hasAttribute(name) {
      return attributes.has(name);
    },
    appendChild(child) {
      element.children.push(child);
      return child;
    },
  };
  return element;
}

function loadRenderer(profile, layoutRows) {
  const slots = layoutRows.flat().filter(Number.isInteger).map((slot) => ({ slot, state: "matched" }));
  const sandbox = vm.createContext({
    document: { createElement: fakeElement },
    grid: fakeElement("div"),
    state: {
      snapshot: {
        slots,
        layout_slot_count: slots.length,
        selected_profile: { slot_number_base: profile.slotNumberBase === undefined ? 1 : profile.slotNumberBase },
      },
      selectedSlot: null,
    },
    getSmartSummaryEntry: () => null,
    getSelectedProfile: () => ({ row_groups: [] }),
    currentLayoutSlotCount: () => slots.length,
    activeLayoutRows: () => layoutRows,
  });
  vm.runInContext(`${FUNCTIONS.map(functionSource).join("\n")}\nthis.__loaded = { ${FUNCTIONS.join(", ")} };`, sandbox);
  const loaded = sandbox.__loaded;
  const target = fakeElement("div");
  // The shipped renderers append a <button class="slot-tile" data-slot> per bay.
  const appendTile = (container, slotValue) => {
    if (!Number.isInteger(slotValue)) {
      const gap = fakeElement("div");
      gap.className = "slot-gap";
      gap.setAttribute("aria-hidden", "true");
      container.appendChild(gap);
      return;
    }
    const tile = fakeElement("button");
    tile.className = "slot-tile state-healthy";
    tile.dataset.slot = String(slotValue);
    container.appendChild(tile);
  };
  const geometry = loaded.buildChassisGeometry(profile, layoutRows);
  loaded.renderChassisRows(layoutRows, geometry, appendTile, target);
  return { loaded, geometry, target };
}

function walk(node, visit) {
  visit(node);
  (node.children || []).forEach((child) => walk(child, visit));
}

function bayTiles(target) {
  const tiles = [];
  walk(target, (node) => {
    if (String(node.className).split(/\s+/).includes("slot-tile") && node.dataset?.slot !== undefined) {
      tiles.push(node);
    }
  });
  return tiles;
}

function decorNodes(target) {
  const nodes = [];
  walk(target, (node) => {
    if (/\bunifi-face-(?:decor|band|row-strip|rack-handle)\b/.test(String(node.className))) {
      nodes.push(node);
    }
  });
  return nodes;
}

function rowCells(target) {
  return target.children
    .filter((node) => String(node.className).split(/\s+/).includes("slot-row"))
    .map((row) => row.children[0].children.map((cell) =>
      cell.dataset?.slot !== undefined ? Number(cell.dataset.slot) : String(cell.className).match(/unifi-face-(touchscreen|ports)/)?.[1] || cell.className));
}

const UNVR = {
  profile: { profileId: "ubiquiti-unvr-front-4", faceStyle: "unifi-drive", faceVariant: "unvr", baySize: "3.5", latchEdge: "bottom" },
  layoutRows: [[0, 1, 2, 3]],
};

const UNVR_PRO = {
  profile: { profileId: "ubiquiti-unvr-pro-front-7", faceStyle: "unifi-drive", faceVariant: "unvr-pro", baySize: "3.5", latchEdge: "bottom" },
  layoutRows: [[0, 1, 2, null], [3, 4, 5, 6]],
};

test("the UNVR Pro top row is touchscreen, bays 1-3, ports; the bottom row is bays 4-7", () => {
  const { target, geometry } = loadRenderer(UNVR_PRO.profile, UNVR_PRO.layoutRows);
  assert.equal(geometry.faceVariant, "unvr-pro");
  assert.deepEqual(rowCells(target), [
    ["touchscreen", 0, 1, 2, "ports"],
    [3, 4, 5, 6],
  ]);
  const [topRow, bottomRow] = target.children
    .filter((node) => String(node.className).split(/\s+/).includes("slot-row"))
    .map((row) => row.children[0]);
  // Five tracks on the top row: the decoration takes a share of one bay width
  // on each side, so bays 1-3 sit offset between the touchscreen and the ports.
  assert.equal(topRow.style.gridTemplateColumns.split(/\s+(?=minmax)/).length, 5);
  assert.equal(bottomRow.style.gridTemplateColumns.split(/\s+(?=minmax)/).length, 4);
  // The layout's empty cell is not drawn as a pill-shaped gap any more.
  walk(target, (node) => assert.notEqual(node.className, "slot-gap"));
});

test("UniFi decoration is never a bay: not a button, no data-slot, aria-hidden, not focusable", () => {
  for (const { profile, layoutRows } of [UNVR, UNVR_PRO]) {
    const { target } = loadRenderer(profile, layoutRows);
    const decor = decorNodes(target);
    // Top and bottom bands on both; the UNVR Pro adds its touchscreen and ports.
    assert.equal(decor.length, profile.faceVariant === "unvr-pro" ? 4 : 2, `${profile.faceVariant} draws its decoration`);
    for (const node of decor) {
      assert.equal(node.tagName, "DIV", node.className);
      assert.equal(node.dataset.slot, undefined, node.className);
      assert.ok(!String(node.className).split(/\s+/).includes("slot-tile"), node.className);
      assert.equal(node.getAttribute("aria-hidden"), "true", node.className);
      assert.equal(node.hasAttribute("tabindex"), false, node.className);
      assert.doesNotMatch(node.innerHTML, /<(?:button|a|input|select)\b|tabindex|data-slot/i, node.className);
    }
    // Bay count and slot indices are exactly the layout's.
    assert.deepEqual(
      bayTiles(target).map((tile) => Number(tile.dataset.slot)),
      layoutRows.flat().filter(Number.isInteger),
    );
  }
});

test("the UNVR face has a System LED bar, five top vents, NVR print and a RESET pinhole", () => {
  const { target } = loadRenderer(UNVR.profile, UNVR.layoutRows);
  assert.deepEqual(rowCells(target), [[0, 1, 2, 3]]);
  const [top] = target.children;
  const bottom = target.children[target.children.length - 1];
  assert.match(top.className, /unifi-face-band-top/);
  assert.match(top.innerHTML, /unifi-face-led-bar/);
  assert.equal((top.innerHTML.match(/class="unifi-face-vent"/g) || []).length, 5);
  assert.match(bottom.className, /unifi-face-band-bottom/);
  assert.match(bottom.innerHTML, />NVR</);
  assert.match(bottom.innerHTML, /unifi-face-reset/);
  assert.match(bottom.innerHTML, /RESET/);
});

test("the UNVR Pro face has five vents above and below, NVR Pro print, ports 1 and 2 and RESET", () => {
  const { target } = loadRenderer(UNVR_PRO.profile, UNVR_PRO.layoutRows);
  const top = target.children[0];
  const bottom = target.children[target.children.length - 1];
  assert.equal((top.innerHTML.match(/class="unifi-face-vent"/g) || []).length, 5);
  assert.equal((bottom.innerHTML.match(/class="unifi-face-vent"/g) || []).length, 5);
  assert.match(bottom.innerHTML, /RESET/);
  const decor = decorNodes(target);
  const screen = decor.find((node) => /unifi-face-touchscreen/.test(node.className));
  const ports = decor.find((node) => /unifi-face-ports/.test(node.className));
  assert.match(screen.innerHTML, /NVR Pro/);
  assert.equal(screen.getAttribute("title"), "Touchscreen (not a bay)");
  assert.match(ports.innerHTML, /unifi-face-port-rj45[\s\S]*>1<[\s\S]*unifi-face-port-sfp[\s\S]*>2</);
  assert.equal(ports.getAttribute("title"), "Network ports (not bays)");
});

test("a UniFi profile without a known variant keeps the plain face and its row groups", () => {
  for (const faceVariant of [undefined, null, "", "not-a-model"]) {
    const { target } = loadRenderer({ ...UNVR_PRO.profile, faceVariant }, UNVR_PRO.layoutRows);
    assert.equal(decorNodes(target).length, 0, String(faceVariant));
    // The shipped row-group path still draws the layout's empty cell as a gap.
    let gaps = 0;
    walk(target, (node) => { if (node.className === "slot-gap") gaps += 1; });
    assert.equal(gaps, 1);
  }
  // Other face styles never pick up UniFi decoration, even with a variant set.
  const { target } = loadRenderer({ ...UNVR.profile, faceStyle: "front-drive" }, UNVR.layoutRows);
  assert.equal(decorNodes(target).length, 0);
});

test("the view profile and chassis chrome carry the face variant", () => {
  assert.match(functionSource("buildViewProfile"), /faceVariant:/);
  assert.match(functionSource("renderViewChrome"), /dataset\.faceVariant/);
  assert.match(functionSource("getSelectedProfile"), /face_variant:/);
});

test("UniFi variant faces drop the grey side plates and the striped vent window", () => {
  assert.match(
    STYLE_SOURCE,
    /\.chassis-shell\[data-face-style="unifi-drive"\]\[data-face-variant\] \.service-zone \{\s*display: none;/,
  );
  assert.match(STYLE_SOURCE, /\.unifi-face-decor \{[^}]*pointer-events: none;/);
});

const FABRIC_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/sas_fabric_view.js"), "utf8");

function sourceFunction(source, name) {
  const saved = APP_SOURCE;
  const start = source.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `function ${name} must exist`);
  // Reuse the comment-aware extractor on the other file by slicing from start.
  const body = source.slice(start);
  const end = (() => {
    let depth = 0;
    let quote = null;
    let line = false;
    let block = false;
    for (let index = body.indexOf("{"); index < body.length; index += 1) {
      const character = body[index];
      const next = body[index + 1];
      if (line) { line = character !== "\n"; continue; }
      if (block) { if (character === "*" && next === "/") { block = false; index += 1; } continue; }
      if (quote) { if (character === "\\") index += 1; else if (character === quote) quote = null; continue; }
      if (character === "/" && next === "/") { line = true; index += 1; continue; }
      if (character === "/" && next === "*") { block = true; index += 1; continue; }
      if (character === "'" || character === '"' || character === "`") { quote = character; continue; }
      if (character === "{") depth += 1;
      else if (character === "}") { depth -= 1; if (depth === 0) return index + 1; }
    }
    return -1;
  })();
  assert.notEqual(end, -1, `${name} must close`);
  void saved;
  return body.slice(0, end);
}

// Codex P2 on #1069: Storage Fabric labelled bays from the zero-based index, so
// on a UNVR Pro the Fabric chip "01" selected the disk the enclosure shows as 02.
for (const [file, source, lookup] of [
  ["app.js", APP_SOURCE, "getSlotById"],
  ["sas_fabric_view.js", FABRIC_SOURCE, "slotByNumber"],
]) {
  test(`${file} bay labels follow the chassis numbering the bays show`, () => {
    const slots = new Map([[0, { slot: 0, slot_label: "01" }], [6, { slot: 6, slot_label: "07" }], [9, { slot: 9, slot_label: "Disk 10" }]]);
    const make = (profile, rows = []) => {
      const sandbox = vm.createContext({
        state: { snapshot: { selected_profile: profile, slots: rows } },
        [lookup]: (slotNumber) => slots.get(slotNumber) || null,
      });
      vm.runInContext(`${sourceFunction(source, "formatSlotLabel")}\nthis.__f = formatSlotLabel;`, sandbox);
      return sandbox.__f;
    };
    const unvrPro = make({ slot_number_base: 1 });
    assert.equal(unvrPro(0), "01", "a known bay uses its own label");
    assert.equal(unvrPro(6), "07");
    assert.equal(unvrPro(3), "04", "a bay without a snapshot row uses the profile base");
    assert.equal(unvrPro(9), "10", "a non-numeric label falls back to the base, never leaks text");
    const plain = make(null);
    assert.equal(plain(3), "03", "profiles without a base keep zero-based labels");
    // The site-wide setting counts from 1 and the layout says nothing (#2061).
    const site = make({ slot_number_base: null }, [{ slot: 0, slot_label: "01" }, { slot: 1, slot_label: "02" }]);
    assert.equal(site(2), "03", "a bay without a row counts like the bays that have one");
  });
}
test("the main page and Storage Fabric number a bay by the same lines", () => {
  assert.equal(
    sourceFunction(FABRIC_SOURCE, "formatSlotLabel").replace("slotByNumber(", "getSlotById("),
    sourceFunction(APP_SOURCE, "formatSlotLabel"),
  );
});
const G2 = {
  profile: { profileId: "ubiquiti-unvr-g2-front-4", faceStyle: "unifi-drive", faceVariant: "unvr-g2", baySize: "3.5" },
  layoutRows: [[0, 1, 2, 3]],
};
const G2_PRO = {
  profile: { profileId: "ubiquiti-unvr-g2-pro-front-8", faceStyle: "unifi-drive", faceVariant: "unvr-g2-pro", baySize: "3.5" },
  layoutRows: [[0, 1, 2, 3], [4, 5, 6, 7]],
};
const ENVR_ROWS = [[0, 1, 2, 3], [4, 5, 6, 7], [8, 9, 10, 11], [12, 13, 14, 15]];
const ENVR = {
  profile: { profileId: "ubiquiti-envr-front-16", faceStyle: "unifi-drive", faceVariant: "envr", baySize: "3.5" },
  layoutRows: ENVR_ROWS,
};
const ENVR_CORE = {
  profile: { profileId: "ubiquiti-envr-core-front-16", faceStyle: "unifi-drive", faceVariant: "envr-core", baySize: "3.5" },
  layoutRows: ENVR_ROWS,
};

function bandText(target, edge) {
  const band = target.children.find((node) => String(node.className).includes(`unifi-face-band-${edge}`));
  return band ? band.innerHTML : "";
}

test("the four layout-only UniFi faces keep every bay a bay and every decoration a decoration", () => {
  for (const { profile, layoutRows } of [G2, G2_PRO, ENVR, ENVR_CORE]) {
    const { target, geometry } = loadRenderer(profile, layoutRows);
    assert.equal(geometry.faceVariant, profile.faceVariant);
    assert.deepEqual(
      bayTiles(target).map((tile) => Number(tile.dataset.slot)),
      layoutRows.flat(),
      `${profile.faceVariant} draws its bays in layout order`,
    );
    for (const node of decorNodes(target)) {
      assert.equal(node.dataset.slot, undefined, node.className);
      assert.equal(node.getAttribute("aria-hidden"), "true", node.className);
      assert.doesNotMatch(node.innerHTML, /<(?:button|a|input|select)\b|tabindex|data-slot/i, node.className);
    }
  }
});

test("the G2 faces print NVR G2 / NVR G2 Pro with a System LED dot, perforated vents and RESET", () => {
  for (const [{ profile, layoutRows }, print] of [[G2, "NVR G2"], [G2_PRO, "NVR G2 Pro"]]) {
    const { target } = loadRenderer(profile, layoutRows);
    const top = bandText(target, "top");
    const bottom = bandText(target, "bottom");
    assert.match(top, /unifi-face-led-dot/);
    assert.match(top, new RegExp(`>${print}<`));
    assert.equal((top.match(/class="unifi-face-vent unifi-face-vent-perforated"/g) || []).length, 4);
    assert.equal((bottom.match(/class="unifi-face-vent unifi-face-vent-perforated"/g) || []).length, 4);
    assert.match(bottom, /RESET/);
  }
});

test("the G2 Pro divider strip prints each column's top bay over its bottom bay", () => {
  const { target } = loadRenderer(G2_PRO.profile, G2_PRO.layoutRows);
  const strips = [];
  walk(target, (node) => {
    if (/\bunifi-face-row-strip\b/.test(String(node.className))) strips.push(node);
  });
  assert.equal(strips.length, 1);
  assert.equal(strips[0].getAttribute("aria-hidden"), "true");
  // Chassis numbers come from the slot labels the app already shows: 1-4 over 5-8.
  assert.deepEqual(
    [...strips[0].innerHTML.matchAll(/data-column-label="([^"]*)"/g)].map((match) => match[1]),
    ["1 / 5", "2 / 6", "3 / 7", "4 / 8"],
  );
});

test("the ENVR faces print their column strips 1/5/9/13 to 4/8/12/16 and differ only in print and port", () => {
  const envr = loadRenderer(ENVR.profile, ENVR.layoutRows).target;
  const core = loadRenderer(ENVR_CORE.profile, ENVR_CORE.layoutRows).target;
  for (const target of [envr, core]) {
    const top = bandText(target, "top");
    assert.match(top, /unifi-face-led-bar/);
    assert.deepEqual(
      [...top.matchAll(/data-column-label="([^"]*)"/g)].map((match) => match[1]),
      ["1 / 5 / 9 / 13", "2 / 6 / 10 / 14", "3 / 7 / 11 / 15", "4 / 8 / 12 / 16"],
    );
    assert.match(top, /RESET/);
    // Rack handles on both ends are decoration on the shell, not cells.
    assert.equal(target.children.filter((node) => /unifi-face-rack-handle/.test(String(node.className))).length, 2);
  }
  assert.match(bandText(envr, "top"), />Enterprise NVR</);
  assert.doesNotMatch(bandText(envr, "top"), /Enterprise NVR Core/);
  assert.match(bandText(envr, "top"), /unifi-face-accessory-port/);
  assert.match(bandText(core, "top"), />Enterprise NVR Core</);
  assert.doesNotMatch(bandText(core, "top"), /unifi-face-accessory-port/);
});

// Codex P2 on #1070: a copy of a G2-Pro or ENVR profile may set
// slot_number_base to 0. The printed strips must then agree with the bays.
test("column and row strips follow the profile's bay-label base", () => {
  const g2pro = loadRenderer({ ...G2_PRO.profile, slotNumberBase: 0 }, G2_PRO.layoutRows).target;
  const strips = [];
  walk(g2pro, (node) => {
    if (/\bunifi-face-row-strip\b/.test(String(node.className))) strips.push(node);
  });
  assert.deepEqual(
    [...strips[0].innerHTML.matchAll(/data-column-label="([^"]*)"/g)].map((match) => match[1]),
    ["0 / 4", "1 / 5", "2 / 6", "3 / 7"],
  );
  const envr = loadRenderer({ ...ENVR.profile, slotNumberBase: 0 }, ENVR.layoutRows).target;
  assert.deepEqual(
    [...bandText(envr, "top").matchAll(/data-column-label="([^"]*)"/g)].map((match) => match[1]),
    ["0 / 4 / 8 / 12", "1 / 5 / 9 / 13", "2 / 6 / 10 / 14", "3 / 7 / 11 / 15"],
  );
});

// Codex P2 on #1070 (PRRT_kwDOSAqK-M6ysJZi): a saved G2-Pro or ENVR chassis
// view drawn over a live enclosure that labels its bays from 0 printed the
// strips from the live snapshot and live profile ("0 / 4") above bays the view
// labels 01 and 05. The strips must come from the saved view's own bays.
test("a saved chassis view prints its strips from its own bay labels, not the live enclosure's", () => {
  for (const { profile, layoutRows, strip } of [
    { ...G2_PRO, strip: "unifi-face-row-strip" },
    { ...ENVR, strip: "unifi-face-band-top" },
  ]) {
    const viewSlots = layoutRows.flat().filter(Number.isInteger).map((slotIndex) => ({
      slot_index: slotIndex,
      slot_label: String(slotIndex + 1).padStart(2, "0"),
      state: "unknown",
      manual_mapping_only: true,
    }));
    const view = {
      id: "pinned-nvr", kind: "ses_enclosure", slot_layout: layoutRows, slots: viewSlots,
      face_style: "unifi-drive", face_variant: profile.faceVariant,
    };
    const withClassList = (tagName) => {
      const element = fakeElement(tagName);
      element.classList = { add() {}, toggle() {}, contains: () => false };
      element.querySelector = () => null;
      return element;
    };
    const { isSmartEntryFailed, displaySlotState } = require("../../app/static/ui_shared_helpers");
    const sandbox = vm.createContext({
      document: { createElement: withClassList },
      grid: withClassList("div"),
      state: {
        // The live enclosure: a different profile with base-0 labels.
        snapshot: {
          slots: layoutRows.flat().filter(Number.isInteger).map((slot) => ({ slot, slot_label: String(slot).padStart(2, "0") })),
          selected_profile: { slot_number_base: 0 },
        },
        selectedSlot: null,
      },
      hideSlotTooltip() {},
      getSelectedPeerContext: () => ({ active: false, peerSlots: new Set() }),
      buildViewProfile: () => ({ ...profile, slotLayout: layoutRows }),
      buildHeatmapContext: () => ({ enabled: false }),
      renderHeatmapControls() {},
      getLiveBackedStorageViewSlot: () => null,
      storageViewRuntimeMatchesFilter: () => true,
      buildStorageViewRuntimeTooltip: () => "",
      storageViewRuntimeShortLabel: () => "",
      storageViewRuntimeSecondaryLabel: () => "",
      storageViewRuntimeTertiaryLabel: () => "",
      stateLabel: () => "",
      isSmartEntryFailed,
      displaySlotState,
      getStorageViewSmartSummaryEntry: () => null,
      applyHeatmapToTile() {},
      bayName() {},
      getSmartSummaryEntry: () => null,
      getSelectedProfile: () => ({ row_groups: [] }),
      currentLayoutSlotCount: () => viewSlots.length,
      activeLayoutRows: () => layoutRows,
    });
    const names = [...FUNCTIONS, "slotOccupancy", "storageViewStripSlotLabel", "applySmartFaultToTile", "renderStorageViewGrid"];
    vm.runInContext(`${names.map(functionSource).join("\n")}\nthis.__render = renderStorageViewGrid;`, sandbox);
    const target = withClassList("div");
    sandbox.__render(view, target);
    const strips = [];
    walk(target, (node) => {
      if (String(node.className).split(/\s+/).includes(strip)) strips.push(node);
    });
    assert.equal(strips.length, 1, `${profile.faceVariant} draws one ${strip}`);
    const labels = [...strips[0].innerHTML.matchAll(/data-column-label="([^"]*)"/g)].map((match) => match[1]);
    assert.equal(labels[0], layoutRows.map((row) => String(row[0] + 1)).join(" / "), profile.faceVariant);
    assert.doesNotMatch(labels.join(" "), /\b0\b/, "no live base-0 label reaches the saved view's strips");
  }
});
