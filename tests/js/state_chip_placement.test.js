"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const ROOT = path.resolve(__dirname, "../..");
const APP_SOURCE = fs.readFileSync(path.join(ROOT, "app/static/app.js"), "utf8");

function functionSource(name) {
  const start = APP_SOURCE.indexOf(`function ${name}(`);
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
    else if (character === "}") {
      depth -= 1;
      if (depth === 0) return APP_SOURCE.slice(start, index + 1);
    }
  }
  assert.fail(`function ${name} must have a complete body`);
}

const { chooseStateChipSpot: choose } = require("../../app/static/app_storage_view_tiles.js")({});

// Part boxes are [left, top, width, height] inside the bay's padding box, as
// measured in Chromium on the shipped layouts (heat map off unless noted).
function bay(width, height, parts) {
  return {
    width,
    height,
    parts: parts.map(([left, top, partWidth, partHeight]) => ({
      left, top, right: left + partWidth, bottom: top + partHeight,
    })),
  };
}

const LAYOUTS = {
  rightLatch3_5: bay(288, 134, [[270, 8, 10, 10], [8, 10, 29, 22], [8, 88, 25, 15], [8, 109, 62, 15], [262, 8, 18, 118]]),
  topLoader: bay(74, 119, [[56, 8, 10, 10], [4, 5, 29, 22], [4, 68, 39, 15], [4, 89, 33, 15]]),
  dense2_5: bay(41, 134, [[23, 8, 10, 10], [8, 30, 29, 22], [8, 88, 25, 15], [8, 109, 25, 15], [8, 8, 9, 18]]),
  dense2_5Heatmap: bay(41, 134, [[23, 8, 10, 10], [8, 30, 29, 22], [8, 8, 9, 18], [6, 55, 29, 28]]),
  unifiHeatmap: bay(288, 100, [[267, 46, 9, 9], [14, 14, 29, 22], [14, 50, 25, 15], [14, 71, 240, 15], [6, 38, 276, 28]]),
  topLatch2_5: bay(112, 134, [[94, 8, 10, 10], [8, 30, 29, 22], [8, 88, 66, 15], [8, 109, 50, 15], [8, 8, 80, 18]]),
  compactRear: bay(101, 249, [[83, 8, 10, 10], [8, 10, 29, 22], [8, 183, 42, 15], [8, 204, 85, 15], [8, 223, 85, 18]]),
};

test("each shipped layout gets a state-chip spot that clears every part", () => {
  const expected = {
    rightLatch3_5: { spot: "beside", hits: 0, right: 30 },
    topLoader: { spot: "under", hits: 0, top: 22 },
    dense2_5: { spot: "middle", hits: 0 },
    dense2_5Heatmap: { spot: "foot", hits: 0 },
    unifiHeatmap: { spot: "corner", hits: 0 },
    topLatch2_5: { spot: "under", hits: 0, top: 30 },
    compactRear: { spot: "beside", hits: 0, right: 22 },
  };
  for (const [name, layout] of Object.entries(LAYOUTS)) {
    const choice = choose([layout]);
    for (const [key, value] of Object.entries(expected[name])) {
      assert.equal(choice[key], value, `${name} ${key}`);
    }
  }
});

test("one spot serves the whole face, so a bay that blocks the corner moves every chip", () => {
  const clearCorner = bay(288, 134, [[8, 10, 29, 22]]);
  assert.equal(choose([clearCorner]).spot, "corner");
  assert.equal(choose([clearCorner, LAYOUTS.rightLatch3_5]).spot, "beside");
});

test("a fully protected bay returns no placement rather than covering content", () => {
  assert.equal(choose([bay(30, 60, [[0, 0, 30, 60]])]), null);
});

test("opposite obstructions need per-bay 12px markers, never a shared overlapping chip", () => {
  const bays = [bay(30, 44, [[0, 0, 14, 44]]), bay(30, 44, [[16, 0, 14, 44]])];
  assert.equal(choose(bays), null, "no shared position clears both bays");
  for (const layout of bays) {
    const choice = choose([layout], 24, 6, true);
    assert.equal(choice.size, 12);
    assert.equal(choice.hits, 0);
    assert.ok(clearOfEveryPart(choice, [layout]), JSON.stringify(choice));
  }
});

test("per-bay full chips take priority over a shared smaller fallback", () => {
  const bays = [bay(56, 70, [[0, 0, 28, 70]]), bay(56, 70, [[28, 0, 28, 70]])];
  assert.equal(choose(bays), null);
  for (const layout of bays) {
    const choice = choose([layout], 24, 6, true);
    assert.equal(choice.size, 24);
    assert.ok(clearOfEveryPart(choice, [layout]), JSON.stringify(choice));
  }
});

test("a chip that only touches a part, under a pixel, still clears it (#1145)", () => {
  // Right-latched 2.5-inch rear bays at 1920 px under Endurance: "beside"
  // grazes the slot number by half a pixel; "middle" would sit on the
  // "100%" values (the wider badge) of some bays.
  const rearRight = (badgeRight) => ({
    width: 91,
    height: 134,
    parts: [[72.66, 8, 82.66, 18], [8, 10, 36.5, 32], [8, 88, 36.7, 103], [8, 109, 60.66, 124], [64.66, 8, 82.66, 126], [6, 48, badgeRight, 72]]
      .map(([left, top, right, bottom]) => ({ left, top, right, bottom })),
  });
  const choice = choose([rearRight(38.91), rearRight(31.69), rearRight(31.69)]);
  assert.equal(choice.spot, "beside");
  assert.equal(choice.hits, 0);
  // A real overlap still steers the chip away: a number pill 2.5px into
  // "beside" sends it to the clear middle of narrow-valued bays.
  const wideNumber = rearRight(31.69);
  wideNumber.parts[1] = { ...wideNumber.parts[1], right: 38.5 };
  assert.deepEqual(choose([wideNumber]), { spot: "middle", hits: 0, right: 31, top: 130, size: 24 });
});

// #1150 / #1151: when no named spot clears every bay, the chip goes to the
// first free place (from the top right) that does, shrinking from 24 px
// through 20 and 16 to a 12 px dot; it never lands on a part.
const clearOfEveryPart = (choice, bays) => bays.every((layout) => {
  const left = layout.width - choice.right - choice.size;
  const chip = { left, top: choice.top, right: left + choice.size, bottom: choice.top + choice.size };
  return left >= 0 && chip.bottom <= layout.height
    && layout.parts.every((part) => chip.right <= part.left || part.right <= chip.left || chip.bottom <= part.top || part.bottom <= chip.top);
});

test("a 3.5-inch right-latched bay at 390 px gets a free place off the number (#1150)", () => {
  // SCALE 24-bay front at 390 px: LED, number pill, temperature badge,
  // device and serial lines, full-height latch. "beside" sat on the number.
  const scale390 = bay(70, 134, [[52, 8, 10, 10], [8, 10, 28.5, 22], [6, 48, 32.9, 24], [8, 88, 28.7, 15], [8, 109, 32, 15], [44, 8, 18, 118]]);
  const choice = choose([scale390]);
  assert.equal(choice.spot, "free");
  assert.equal(choice.hits, 0);
  assert.ok(choice.size < 24, "no full chip fits; a smaller one does");
  assert.ok(clearOfEveryPart(choice, [scale390]), JSON.stringify(choice));
  // With the heat map off the gap under the number holds a full chip.
  const scaleOff = bay(70, 134, [[52, 8, 10, 10], [8, 10, 28.5, 22], [8, 88, 28.7, 15], [8, 109, 32, 15], [44, 8, 18, 118]]);
  const off = choose([scaleOff]);
  assert.deepEqual([off.spot, off.size], ["free", 24]);
  assert.ok(clearOfEveryPart(off, [scaleOff]), JSON.stringify(off));
});

test("dense sleds with a rotated hours value and empty bays keep the chip off the value (#1151)", () => {
  // 1x24 top-latched 2.5-inch sleds: a bay with "52,345" up the sled and
  // an empty bay with "--". The foot spot sat on the value's first digit.
  const hours = bay(41, 134, [[23, 8, 10, 10], [8, 30, 28.5, 22], [8, 8, 9.3, 18], [6, 58, 16.7, 51.4]]);
  const empty = bay(41, 134, [[23, 8, 10, 10], [8, 30, 28.5, 22], [8, 8, 9.3, 18], [6, 58.8, 16.7, 22.4]]);
  const choice = choose([hours, empty, hours]);
  for (const layout of [hours, empty]) {
    const own = choice || choose([layout], 24, 6, true);
    assert.equal(own.hits, 0);
    assert.ok(clearOfEveryPart(own, [layout]), JSON.stringify(own));
  }
});

test("a bay with no free place for even a dot never returns an overlapping placement", () => {
  assert.equal(choose([bay(30, 30, [[0, 0, 30, 30]])]), null);
});

test("M.2 cards put the chip beside the gold latch, or top-left when a short card is mounted", () => {
  // 2280 card on the Hyper M.2 board: hole, slot label, size tag, gold latch.
  const card2280 = bay(334, 86, [[5, 37, 12, 12], [33, 12, 36, 15], [77, 11, 111, 18], [319, 21, 10, 44], [33, 35, 270, 17], [33, 57, 270, 17]]);
  assert.deepEqual(choose([card2280]), { spot: "beside", hits: 0, right: 19, top: 69, size: 24 });
  // A 2230 card is 150px wide and its size tag runs to the edge, so no
  // right-hand spot is clear on both; above the screw hole is.
  const card2230 = bay(150, 86, [[5, 37, 12, 12], [33, 12, 36, 15], [77, 11, 73, 18], [135, 21, 10, 44], [33, 35, 90, 17], [33, 57, 90, 17]]);
  assert.equal(choose([card2280, card2230]).spot, "start");
  assert.equal(choose([card2280, card2230]).hits, 0);
});

test("selection passes, renders and heat-map refreshes all re-place the chips", () => {
  // finishGridRender runs refreshGridSelectionState, so renders are covered too.
  const renderGrid = APP_SOURCE.slice(APP_SOURCE.indexOf("  function renderGrid() {"), APP_SOURCE.indexOf("  function kvRow("));
  assert.match(renderGrid, /const finishGridRender = \(\) => \{[^}]*refreshGridSelectionState\(\);/s);
  assert.match(functionSource("refreshGridSelectionState"), /scheduleStateChipPlacement\(\)/);
  assert.match(functionSource("refreshHeatmapTileOverlays"), /scheduleStateChipPlacement\(\)/);
  assert.match(APP_SOURCE, /const shellResizeObserver = new ResizeObserver\(scheduleStateChipPlacement\);\s*shellResizeObserver\.observe\(grid\);/);
  // #925: selected, peer and Connections bays keep their chip too, so every bay
  // steers the spot and no bay is skipped.
  const place = functionSource("placeStateChips");
  assert.match(place, /grid\.querySelectorAll\("\.slot-tile\[data-slot\]"\)/);
  assert.doesNotMatch(place, /:not\(|selected|peer-highlight|fabric-highlight/);
});

// ---- #1707: quantized obstacle dedup and batched badge/chip layout parity ----

test("quantized obstacle dedup collapses jittered bays without losing subpixel clearances (#1707)", () => {
  const jittered = Array.from({ length: 240 }, (_, index) => {
    const dx = ((index % 5) - 2) * 0.08;
    const dy = ((index % 3) - 1) * 0.08;
    return {
      width: 70 + dx,
      height: 134 + dy,
      parts: [
        [52, 8, 10, 10],
        [8, 10, 28.5, 22],
        [8, 88, 28.7, 15],
        [8, 109, 32, 15],
        [44, 8, 18, 118],
      ].map(([left, top, width, height]) => ({
        left: left + dx,
        top: top + dy,
        right: left + width + dx,
        bottom: top + height + dy,
      })),
    };
  });
  const choice = choose(jittered);
  assert.ok(choice, "shared free spot found across 240 jittered bays");
  assert.equal(choice.spot, "free");
  assert.equal(choice.size, 24);
  assert.ok(clearOfEveryPart(choice, jittered), JSON.stringify(choice));

  // Adversarial subpixel width pair: 0.2px width difference must still clear every bay.
  const narrow = { width: 100.0, height: 60, parts: [{ left: 60, top: 0, right: 98, bottom: 60 }, { left: 0, top: 0, right: 36, bottom: 60 }] };
  const wider = { width: 100.2, height: 60, parts: [{ left: 60, top: 0, right: 98, bottom: 60 }, { left: 0, top: 0, right: 36, bottom: 60 }] };
  const pairChoice = choose([narrow, wider]);
  if (pairChoice) {
    assert.ok(clearOfEveryPart(pairChoice, [narrow, wider]), JSON.stringify(pairChoice));
  }
});

test("exact fallback preserves shared state-chip placement when quantized merging narrows an opening (#1707)", () => {
  // Widths 64 and 64.1875 fall in the same 0.5px quantized bucket; merging
  // expands left/right obstacles into a synthetic opening narrower than 24px,
  // but right: 28px clears both real bays and an unobstructed third bay.
  const bays = [
    bay(64, 100, [[0, 0, 12, 100], [36, 0, 28, 100]]),
    bay(64.1875, 100, [[0, 0, 12.1875, 100], [36.1875, 0, 28, 100]]),
    bay(64, 100, []),
  ];
  const choice = choose(bays);
  assert.ok(choice, "exact fallback recovers shared placement");
  assert.equal(choice.spot, "free");
  assert.equal(choice.size, 24);
  assert.equal(choice.right, 28);
  assert.equal(choice.hits, 0);
  assert.ok(clearOfEveryPart(choice, bays), JSON.stringify(choice));
});

test("fitHeatmapBadges and placeStateChips preserve exact output while batching style reads (#1707)", () => {
  const styleProps = () => {
    const values = new Map();
    return {
      borderWidth: "",
      padding: "",
      visibility: "",
      setProperty(name, value) { values.set(name, String(value)); },
      getPropertyValue(name) { return values.get(name) || ""; },
      removeProperty(name) { values.delete(name); },
      snapshot() { return Object.fromEntries(values); },
    };
  };

  function buildScenario({ bayCount = 120, tallLongIndex = 95, shortLongIndex = 110, forcePerBay = false } = {}) {
    let styleCalls = 0;
    const makeBadge = (tile, value, isTall) => {
      const badge = {
        parentElement: tile,
        className: "slot-heatmap-value",
        dataset: {},
        style: styleProps(),
        textContent: value,
        get clientWidth() { return isTall ? 29 : 80; },
        get clientHeight() { return isTall ? 28 : 22; },
        get scrollWidth() {
          const fit = this.dataset.fit || "";
          const charWidth = fit.includes("small") ? 5 : 7;
          if (fit.includes("vertical")) return 18;
          return this.textContent.length * charWidth;
        },
        get scrollHeight() {
          const fit = this.dataset.fit || "";
          if (fit.includes("vertical")) {
            return this.textContent.length * (fit.includes("small") ? 5 : 7);
          }
          return 18;
        },
        getBoundingClientRect() {
          const base = tile.getBoundingClientRect();
          return isTall
            ? { left: base.left + 6, top: base.top + 48, right: base.left + 35, bottom: base.top + 76, width: 29, height: 28 }
            : { left: base.left + 8, top: base.top + 38, right: base.left + 88, bottom: base.top + 60, width: 80, height: 22 };
        },
      };
      return badge;
    };

    const tiles = Array.from({ length: bayCount }, (_, index) => {
      const isTall = index < bayCount / 2;
      const width = isTall ? 41 : 120;
      const height = isTall ? 134 : 70;
      const x = (index % 12) * 140;
      const y = Math.floor(index / 12) * 150;
      const value = index === tallLongIndex
        ? "12.3 TB/yr"
        : index === shortLongIndex
          ? "99,999 hr"
          : "32 C";
      const tile = {
        className: isTall ? "slot-tile heatmap-active tall-bay" : "slot-tile heatmap-active short-bay",
        dataset: { slot: String(index) },
        style: styleProps(),
        clientLeft: 1,
        clientTop: 1,
        clientWidth: width,
        clientHeight: height,
        getBoundingClientRect: () => ({ left: x, top: y, right: x + width + 2, bottom: y + height + 2, width: width + 2, height: height + 2 }),
        querySelectorAll(selector) {
          if (selector.includes(":scope")) return [];
          const obstacleList = [badge];
          if (forcePerBay) {
            obstacleList.push({
              className: "slot-latch",
              style: styleProps(),
              getBoundingClientRect: () => (index % 2 === 0
                ? { left: x + 1, top: y + 1, right: x + 1 + Math.floor(width / 2), bottom: y + 1 + height, width: Math.floor(width / 2), height }
                : { left: x + 1 + Math.ceil(width / 2), top: y + 1, right: x + 1 + width, bottom: y + 1 + height, width: Math.floor(width / 2), height }),
            });
          }
          return obstacleList;
        },
      };
      const badge = makeBadge(tile, value, isTall);
      tile._badge = badge;
      return tile;
    });

    const chassisShell = { dataset: {}, style: styleProps() };
    const grid = {
      querySelectorAll(selector) {
        if (selector.includes("slot-heatmap-value")) return tiles.map((tile) => tile._badge);
        if (selector === ".slot-tile[data-slot]") return tiles;
        return [];
      },
    };
    const getComputedStyle = () => {
      styleCalls += 1;
      return {
        "border-left-width": "1px",
        "border-top-width": "1px",
        "border-right-width": "1px",
        "border-bottom-width": "1px",
        "padding-left": "4px",
        "padding-top": "4px",
        "padding-right": "4px",
        "padding-bottom": "4px",
        borderRightWidth: "1px",
        borderBottomWidth: "1px",
        visibility: "visible",
      };
    };
    const vmSandbox = vm.createContext({
      Map,
      Set,
      Array,
      Math,
      Number,
      Object,
      parseFloat,
      grid,
      chassisShell,
      slotScrollHint: null,
      getComputedStyle,
      chooseStateChipSpot: choose,
      stateChipFrameId: null,
      STATE_CHIP_OBSTACLES: ".slot-heatmap-value, .slot-latch",
    });
    vm.runInContext(
      `${functionSource("fitHeatmapBadges")}\n${functionSource("placeStateChips")}\nthis.run = placeStateChips;`,
      vmSandbox,
    );
    vmSandbox.run();
    return { tiles, chassisShell, styleCalls };
  }

  // Tall bay longest value "12.3 TB/yr" (10 chars) needs compact vertical small / compact small:
  // at "vertical" (scrollHeight=70>28), "vertical small" (50>28), "compact small" ("12.3 TB", 7*5=35>29),
  // "compact vertical small" (7*5=35>28), "compact vertical small tight" ("12.3TB", 6*5=30>28 -> applies final step).
  const shared = buildScenario({ bayCount: 120, tallLongIndex: 47, shortLongIndex: 110 });
  const tallBadges = shared.tiles.slice(0, 60).map((tile) => tile._badge);
  const shortBadges = shared.tiles.slice(60).map((tile) => tile._badge);
  assert.ok(tallBadges.every((badge) => badge.dataset.fit === "compact vertical small tight"));
  assert.equal(tallBadges[47].textContent, "12.3TB");
  assert.equal(tallBadges[0].textContent, "32");
  // Short bay longest value "99,999 hr" (9 chars): 9*7=63 <= 80 fits immediately without stepping down!
  assert.ok(shortBadges.every((badge) => badge.dataset.fit === undefined));
  assert.equal(shared.chassisShell.dataset.chipSpot, "corner");
  assert.equal(shared.chassisShell.dataset.chipSize, 24);
  // Cached tile/part styles: only 2 tile classes + 2 part visibility keys instead of 120 * 7+ calls!
  assert.ok(shared.styleCalls <= 10, `expected batched/cached getComputedStyle calls, got ${shared.styleCalls}`);

  // Per-bay fallback when opposite obstructions prevent any shared spot.
  const perBay = buildScenario({ bayCount: 8, tallLongIndex: -1, shortLongIndex: -1, forcePerBay: true });
  assert.equal(perBay.chassisShell.dataset.chipSpot, "free");
  assert.equal(perBay.chassisShell.dataset.chipSize, undefined);
  assert.ok(perBay.tiles.some((tile) => tile.dataset.chipSize !== undefined || tile.dataset.chipHidden === "true"));
});

test("clearSlotNumberFromLed drops long bay labels below the status light only when they collide (#2019)", () => {
  const makeTile = (numRect, ledRect, label = "1024", ...states) => {
    const classes = new Set(["slot-tile", ...states]);
    return {
      classList: {
        add: (name) => classes.add(name),
        remove: (name) => classes.delete(name),
        contains: (name) => classes.has(name),
      },
      querySelector(selector) {
        if (selector.includes(".slot-number")) return { textContent: label, clientWidth: numRect.width, getBoundingClientRect: () => numRect };
        if (selector.includes(".slot-status-led")) return { clientWidth: ledRect.width, getBoundingClientRect: () => ledRect };
        return null;
      },
    };
  };
  const colliding = makeTile(
    { left: 89, top: 10, right: 136, bottom: 32, width: 47, height: 22 },
    { left: 123, top: 13, right: 133, bottom: 23, width: 10, height: 10 },
  );
  const clear = makeTile(
    { left: 89, top: 10, right: 118, bottom: 32, width: 29, height: 22 },
    { left: 123, top: 13, right: 133, bottom: 23, width: 10, height: 10 },
  );
  // A short label, and every bay that needs the room for its state sign, stay as they are.
  const rects = [{ left: 89, top: 10, right: 136, bottom: 32, width: 47, height: 22 }, { left: 123, top: 13, right: 133, bottom: 23, width: 10, height: 10 }];
  const untouched = [makeTile(...rects, "01"), ...["state-fault", "state-identify", "heatmap-active", "heatmap-missing"].map((name) => makeTile(...rects, "1024", name))];
  const sandbox = vm.createContext({
    window: {}, chassisShell: { dataset: {} },
    grid: { querySelectorAll: () => [colliding, clear, ...untouched] },
  });
  vm.runInContext(`${functionSource("clearSlotNumberFromLed")}\nthis.run = clearSlotNumberFromLed;`, sandbox);
  sandbox.run();
  assert.equal(colliding.classList.contains("slot-number-below-led"), true);
  assert.equal(clear.classList.contains("slot-number-below-led"), false);
  for (const tile of untouched) assert.equal(tile.classList.contains("slot-number-below-led"), false);
});
