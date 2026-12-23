"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");
const H = require("./helpers/fabric_topology");
const { Crawler } = require("../../qa/ui-crawl/crawler");
const { loadInventory } = require("../../qa/ui-crawl/inventory");

const decode = (text) => text.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");
const texts = (body) => [...body.matchAll(/<text\b[^>]*>([^<]*)<\/text>/g)].map((match) => decode(match[1]));

// A QuantaStor shelf reports no lanes and draws no bundle: it has no link label.
for (const [name, { fabric }] of Object.entries(H.producerCases()).filter(([name]) => name !== "quantastor_health")) {
  for (const pinned of [false, true]) {
    test(`${name}: Topology link names start with their visible words, ${pinned ? "pinned" : "unpinned"}`, () => {
      const T = H.loadTopology();
      const model = T.buildTopologyModel(fabric);
      const links = model.links.filter((link) => link.bundle || link.lanesState === "reported");
      assert.ok(links.length > 0);
      for (const link of links) {
        const html = T.renderTopology(model, pinned ? { pin: { kind: "link", id: link.id } } : {});
        const labels = [...html.matchAll(/<g class="topo-link-label[^>]*data-topo-link="([^"]*)" aria-label="([^"]*)">([\s\S]*?)<\/g>/g)];
        const label = labels.find((match) => decode(match[1]) === link.id);
        assert.ok(label, link.id);
        const visible = texts(label[3]).join(" ");
        assert.ok(visible.length > 0);
        // Approved design: a path into a physical enclosure is named "Path ..."; any other link "Link ...".
        const noun = link.bundle && model.groupById.get(link.target)?.enclosure ? "Path" : "Link";
        assert.ok(decode(label[2]).startsWith(`${visible}, ${noun} `), `${visible} must lead ${decode(label[2])}`);
        if (pinned) assert.match(label[0], /is-pinned/);
      }
    });
  }
}

test("multiline SVG node and link text keeps word separators without changing line contents", () => {
  const T = H.loadTopology();
  const model = T.buildTopologyModel(H.producerCases().core_cascade.fabric);
  const html = T.renderTopology(model, {});
  let multiline = 0;
  for (const match of html.matchAll(/<g class="topo-(?:node|link-label)[^>]*>([\s\S]*?)<\/g>/g)) {
    const lines = texts(match[1]);
    if (lines.length < 2) continue;
    multiline += 1;
    const separators = [...match[1].matchAll(/<\/text>([\s\S]*?)<text\b/g)];
    assert.equal(separators.length, lines.length - 1);
    for (const separator of separators) assert.match(separator[1], /^\s+$/);
  }
  assert.ok(multiline > 0);
});

function known(state, selector, type = "axe-label-content-name-mismatch") {
  const finding = { type, selector };
  Crawler.prototype.markKnown.call({ inventory: loadInventory() }, { state, findings: [], widths: [{ findings: [finding] }] });
  return finding.known;
}

test("Topology label mismatches are not covered by the original bay-tile and Rename issue", () => {
  for (const state of ["fabric.topology", "fabric.topology.pin", "fabric.topology.drawn"]) {
    for (const selector of ['.topo-link-label.is-bundle[role="button"]', '.is-lanes-reported.topo-link-label[role="button"]', '.topo-node.kind-host[role="button"]']) {
      assert.equal(known(state, selector), undefined, `${state}: ${selector}`);
    }
  }
  assert.equal(known("main.default", "#enclosure-alias-edit-button"), undefined);
  assert.equal(known("main.heatmap", 'button[data-slot="0"]'), undefined);
  assert.equal(known("main.heatmap.select", ".peer-highlight"), undefined);
  assert.equal(known("main.default", ".new-component"), undefined);
  assert.equal(known("fabric.topology", 'button[data-slot="0"]'), undefined);
  assert.equal(known("main.heatmap", 'button[data-slot="0"]', "axe-button-name"), undefined);
});
