"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");
const modulePath = require.resolve("../../app/static/app_storage_view_tiles.js");

test("storage-view tiles load in both a browser and CommonJS without page state", () => {
  const browser = vm.createContext({});
  vm.runInContext(fs.readFileSync(modulePath, "utf8"), browser);
  assert.deepEqual(Object.keys(browser), ["createStorageViewTiles"]);
  const helpers = {
    slotOccupancy: slot => slot.occupied ? "present" : "empty",
    escapeHtml: value => String(value).replaceAll("<", "&lt;"),
    stateLabel: () => "Empty",
  };
  const createTiles = require(modulePath);
  for (const factory of [createTiles, browser.createStorageViewTiles]) {
    const tiles = factory(helpers);
    const slot = { slot_index: 0, device_name: "<demo>", occupied: true, slot_size: "2280" };
    const nvme = { kind: "nvme_carrier", template_id: "nvme-carrier-4" };
    const markup = tiles.buildNvmeRuntimeTileMarkup(slot, nvme);
    assert.match(markup, /Form Factor: 2280/);
    assert.match(markup, /&lt;demo>/);
    const board = tiles.nvmeCarrierBoardLayout(nvme);
    const short = tiles.nvmeCarrierSlotMetrics(slot, 0, board);
    const long = tiles.nvmeCarrierSlotMetrics({ ...slot, slot_size: "22110" }, 0, board);
    assert.equal(short.top, long.top);
    assert.ok(parseFloat(short.width) < parseFloat(long.width));
  }
});
