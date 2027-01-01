// The shipping Topology renderer on thirteen invented fabric shapes.
//
//   node --test tests/js/fabric_topology_generality.test.js
//
// The fixtures are synthetic Linux SAS transport surveys run through the SCALE
// real builder (tests/topology_generality_fixtures.py writes the fixtures). Each must render without an error
// and without inventing anything: every PHY number, SAS address and name on
// the page has to be in the fixture, and nothing of a captured real system
// may appear.
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const H = require("./helpers/fabric_topology");
const T = H.loadTopology();
const { fixtures } = JSON.parse(fs.readFileSync(path.join(H.ROOT, "tests/fixtures/sas_fabric/topology_generality.json"), "utf8"));
const byId = Object.fromEntries(fixtures.map((fixture) => [fixture.id, fixture]));
const build = (fixture, width = 1150, change = (fabric) => fabric) => {
  const fabric = change(JSON.parse(JSON.stringify(fixture.fabric)));
  return T.buildTopologyModel(fabric, { ...JSON.parse(JSON.stringify(fixture.options)), width, height: 900, enclosureHref: (id) => `view?enclosure=${id}` });
};
// The renderer runs in its own context, so its arrays are another realm's: compare as JSON.
const same = (actual, expected, message) => assert.equal(JSON.stringify(actual), JSON.stringify(expected), message);
const escapeRegExp = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const decode = (text) => text.replace(/<[^>]*>/g, " ").replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");

// Everything the page can say about a model: the drawing's text and names,
// the text around it, every check line, hover card, inspector table and trace line.
function everyText(model) {
  const html = T.renderTopology(model, {});
  const texts = [decode(html)];
  for (const match of html.matchAll(/aria-label="([^"]*)"/g)) texts.push(decode(match[1]));
  for (const check of model.checks) texts.push(check.title, ...check.lines, ...check.notes);
  const refs = [...model.nodes.map((entry) => ({ kind: "node", id: entry.id })), ...model.bays.map((bay) => ({ kind: "bay", id: bay.bayId })),
    ...[...model.portByKey.keys()].map((id) => ({ kind: "port", id })), ...model.links.map((link) => ({ kind: "link", id: link.id }))];
  for (const ref of refs) {
    const card = T.cardFor(model, ref);
    if (card) texts.push(card.title, ...card.rows.flatMap((row) => [row.label, row.value]));
    const detail = T.detailFor(model, ref);
    if (detail) texts.push(detail.title, decode(detail.html));
    texts.push(decode(/data-topology-pin>([^<]*)</.exec(T.renderTopology(model, { pin: ref }))[1]));
  }
  return { html, texts: texts.map(String) };
}

// What a fixture contains, to hold the page against.
function known(fixture) {
  const all = JSON.stringify([fixture.fabric, fixture.options]);
  const phys = new Set();
  const walk = (value, key) => {
    if (Array.isArray(value)) value.forEach((item) => walk(item, key));
    else if (value && typeof value === "object") Object.entries(value).forEach(([name, item]) => walk(item, name));
    else if (/phy/i.test(key || "") && Number.isInteger(value)) phys.add(value);
    else if (typeof value === "string") for (const found of value.matchAll(/phy-[0-9]+(?::[0-9]+)*:([0-9]+)/g)) phys.add(Number(found[1]));
  };
  walk([fixture.fabric, fixture.options]);
  const addresses = [...new Set((all.match(/[0-9a-f]{16}/g) || []))];
  return { all, phys, addresses };
}

// Each PHY owner's own PHY numbers: its PHY rows and its census ports. A
// chip seen via several HBAs owns its members' PHYs.
function ownerPhys(fixture, model) {
  const byOwner = new Map();
  const add = (id, phy) => {
    if (!Number.isInteger(phy)) return;
    if (!byOwner.has(id)) byOwner.set(id, new Set());
    byOwner.get(id).add(phy);
  };
  for (const node of fixture.fabric.nodes) for (const row of [...(node.raw?.phys || []), ...(node.raw?.phy_rows || [])]) add(node.id, row.phy);
  for (const port of fixture.fabric.raw?.sas_transport_ports || []) for (const phy of port.phys || []) add(port.owner_id, phy);
  return (id) => new Set([id, ...model.nodes.filter((entry) => entry.mergedInto === id).map((entry) => entry.id)].flatMap((owner) => [...(byOwner.get(owner) || [])]));
}

const numbers = (text) => (String(text).match(/[0-9]+/g) || []).map(Number);

// The PHY numbers a cable's card or inspector row gives, each held against
// the PHYs of the end it names: unlabeled numerals, both ends of a range and
// the far side included. Returns what is not that end's.
function cableRowFaults(row, link, phys) {
  const faults = [];
  const check = (values, owner, where) => {
    const own = phys(owner);
    for (const value of values) if (!own.has(value)) faults.push(`${where}: PHY ${value} is not a PHY of ${owner}`);
  };
  const ends = /^(.*?) at (.+?)(?: ↔ (.*?) at (.+))?$/.exec(row.value || "");
  if (row.label === "PHYs") {
    if (!ends) faults.push(`PHYs row not in "near at end ↔ far at end" form: ${row.value}`);
    else {
      check(numbers(ends[1]), link.source, "near end");
      if (ends[3] !== undefined) check(numbers(ends[3]), link.target, "far end");
    }
  } else if (row.label === "Per lane") {
    for (const part of String(row.value).split("; ")) check(numbers(part.split(":")[0]), link.source, "per lane");
  } else if (row.label === "Below both ends' max") {
    for (const part of String(row.value).split(", ")) {
      const lane = /PHY ([0-9]+) ↔ ([0-9]+)/.exec(part);
      if (!lane) faults.push(`lane row not read as PHY pairs: ${part}`);
      else { check([Number(lane[1])], link.source, "lane near"); check([Number(lane[2])], link.target, "lane far"); }
    }
  } else if (/^Errors at /.test(row.label)) {
    const far = row.label.includes("(far end");
    for (const part of String(row.value).split(/; |, (?=PHY)/)) {
      const named = /^PHYs? ([0-9–, ]+):/.exec(part);
      if (named) check(numbers(named[1]), far ? link.target : link.source, row.label);
    }
  }
  return faults;
}

const kvRows = (html) => [...String(html).matchAll(/<span class="kv-label">([^<]*)<\/span><span class="kv-value">([^<]*)<\/span>/g)]
  .map(([, label, value]) => ({ label: decode(label), value: decode(value) }));

// Hardware strings outside these invented fabrics: none may reach a synthetic fabric's page.
const OURS = /\bLSI\b|SAS3x|SMCDRS|Supermicro|QuantaStor|\bmpr[0-9]/;

for (const fixture of fixtures) {
  test(`${fixture.id}: renders at two widths, every bay once, every line finite, every name led by its text`, () => {
    for (const width of [1150, 3372]) {
      const model = build(fixture, width);
      const html = T.renderTopology(model, {});
      assert.equal(model.counts.baysPlaced, model.counts.bayNodes, `${width}: every bay is placed once`);
      assert.equal(Boolean(model.transport), fixture.transport, `${width}: transport is ${fixture.transport ? "read" : "not read"}`);
      for (const link of model.links) for (const [x, y] of (link.points || []).concat(...(link.shape || []))) assert.ok(Number.isFinite(x) && Number.isFinite(y), `${width}: ${link.id} is routed with finite points`);
      for (const item of [...model.nodes.filter((entry) => !entry.mergedInto && !entry.physical), ...model.groups]) assert.ok([item.x, item.y, item.w, item.h].every(Number.isFinite), `${width}: ${item.id} has a place`);
      assert.ok(!model.notices.some((notice) => /^Not drawn|could not be routed/.test(notice)), `${width}: nothing is left undrawn (${model.notices.join(" | ")})`);
      // Every button and every link of the drawing.
      const named = [...html.matchAll(/<(g|a) class="topo-[^"]*"[^>]*(?:role="button"|href="[^"]*")[^>]*aria-label="([^"]*)"[^>]*>([\s\S]*?)<\/\1>/g)];
      assert.ok(named.length > 0);
      for (const [, tag, label, body] of named) {
        const visible = [...body.matchAll(/<text\b[^>]*>([^<]*)<\/text>/g)].map((found) => decode(found[1]).trim()).join(" ");
        assert.ok(decode(label).startsWith(visible), `${width}: <${tag}> "${visible}" leads its accessible name`);
        assert.ok(!/<title/.test(body), `${width}: no native tooltip on "${visible}"`);
      }
    }
  });

  test(`${fixture.id}: says nothing it was not given`, () => {
    const model = build(fixture);
    const { texts } = everyText(model);
    const { all, phys, addresses } = known(fixture);
    for (const text of texts) {
      assert.ok(!/\b(undefined|null|NaN)\b/.test(text), `no undefined, null or NaN: …${text.slice(0, 160)}…`);
      assert.ok(!OURS.test(text), `nothing of a captured system: ${OURS.exec(text)?.[0]} in …${text.slice(Math.max(0, (OURS.exec(text)?.index || 0) - 60), (OURS.exec(text)?.index || 0) + 40)}…`);
      // PHY numbers: "PHY 3", "PHY 0–7", "PHY 4, 6", "PHYs 0–3 | 4–11".
      for (const found of text.matchAll(/PHYs? ((?:[0-9]+(?:–[0-9]+)?(?:, | \| )?)+)/g)) {
        for (const number of found[1].match(/[0-9]+/g)) assert.ok(phys.has(Number(number)), `PHY ${number} is in the fixture: "${found[0]}"`);
      }
      // Whole SAS addresses, and their short forms.
      for (const found of text.match(/[0-9a-f]{16}/g) || []) assert.ok(all.includes(found), `address ${found} is in the fixture`);
      for (const found of text.matchAll(/…([0-9a-f]{4,16})\b/g)) assert.ok(addresses.some((address) => address.endsWith(found[1])), `short address …${found[1]} is the end of an address in the fixture`);
    }
  });

  test(`${fixture.id}: each card and inspector names only its own owner's PHYs`, () => {
    const model = build(fixture);
    const phys = ownerPhys(fixture, model);
    const faults = [];
    for (const link of model.links.filter((entry) => entry.lanes)) {
      const rows = [...T.cardFor(model, { kind: "link", id: link.id }).rows, ...kvRows(T.detailFor(model, { kind: "link", id: link.id })?.html || "")];
      assert.ok(rows.some((row) => row.label === "PHYs"), `${link.id}: a PHYs row`);
      for (const row of rows) faults.push(...cableRowFaults(row, link, phys).map((fault) => `${link.id}: ${fault}`));
    }
    for (const port of model.portByKey.values()) {
      const path = T.cardFor(model, { kind: "port", id: port.key }).rows.find((row) => row.label === "Path");
      const named = path ? /PHY ([0-9]+)/.exec(path.value) : null;
      if (!named) continue;
      assert.ok(port.expanderId, `${port.key}: a PHY is named only on a read expander`);
      if (!phys(port.expanderId).has(Number(named[1]))) faults.push(`${port.key}: PHY ${named[1]} is not a PHY of ${port.expanderId}`);
    }
    same(faults, [], faults.join("\n"));
  });

  test(`${fixture.id}: each card and inspector names only its own owner's SAS addresses`, () => {
    const model = build(fixture);
    const faults = [];
    const hex = (text) => (String(text).match(/[0-9a-f]{16}/g) || []);
    // A port's own address: what its own path rows give as the port's
    // address, by the port's member device, never another path of the bay;
    // what it is attached to is the far side's, not its own.
    const ownOf = (port, field) => {
      const trace = fixture.fabric.traces.find((entry) => entry.id === port.bayId);
      return new Set([...(trace?.metrics?.path_states || []), ...(trace?.metrics?.sas_transport_ports || []), ...(trace?.metrics?.mpr_devices || [])]
        .filter((row) => (row.device_name || row.member_device_name || "") === port.device)
        .map((row) => row[field]).filter((value) => typeof value === "string").map((value) => value.toLowerCase().replace(/^0x/, "")));
    };
    const nodeAddress = (id) => {
      const node = fixture.fabric.nodes.find((entry) => entry.id === id);
      return String(node?.raw?.sas_address || "").toLowerCase();
    };
    for (const port of model.portByKey.values()) {
      const rows = [...T.cardFor(model, { kind: "port", id: port.key }).rows, ...kvRows(T.detailFor(model, { kind: "port", id: port.key })?.html || "")];
      for (const row of rows.filter((entry) => /SAS address/i.test(entry.label))) {
        const own = ownOf(port, /attached/i.test(row.label) ? "attached_sas_address" : "sas_address");
        for (const value of hex(row.value)) if (!own.has(value)) faults.push(`${port.key}: ${row.label} ${value} is not this port's own address`);
      }
      const path = rows.find((entry) => entry.label === "Path");
      const shown = path ? hex(path.value) : [];
      if (shown.length) {
        assert.ok(port.expanderId, `${port.key}: an expander address only on a read expander`);
        const chip = model.nodeById.get(port.expanderId);
        const allowed = new Set([port.expanderId, ...(chip?.mergedInto ? [chip.mergedInto] : []), ...((model.nodeById.get(chip?.mergedInto || port.expanderId)?.rows || []).map((row) => row.id))].map(nodeAddress).filter(Boolean));
        for (const value of shown) if (!allowed.has(value)) faults.push(`${port.key}: Path names ${value}, not its own expander's address`);
      }
    }
    for (const entry of model.nodes.filter((item) => item.kind === "expander" && !item.mergedInto && !item.stubGroup)) {
      const row = T.cardFor(model, { kind: "node", id: entry.id })?.rows.find((item) => item.label === "SAS address");
      if (!row) continue;
      const allowed = new Set([entry.id, ...(entry.rows || []).map((item) => item.id)].map(nodeAddress).filter(Boolean));
      for (const value of hex(row.value)) if (!allowed.has(value)) faults.push(`${entry.id}: SAS address ${value} is not its own`);
    }
    same(faults, [], faults.join("\n"));
  });

  test(`${fixture.id}: findings only where the fixture has a fault`, () => {
    const model = build(fixture);
    const found = model.checks.filter((check) => check.status === "critical" || check.status === "warning").map((check) => `${check.status}: ${check.title}: ${check.lines.join(" | ")}`);
    // Only the three-level cascade has counters on a PHY; nothing else has anything wrong.
    if (fixture.id.startsWith("cascade3")) same(found.map((line) => line.split(":").slice(0, 2).join(":")), ["warning: No PHY errors on the cables' lanes"], found.join("\n"));
    else same(found, [], found.join("\n"));
    assert.ok(![...model.flags.values()].flat().some((flag) => flag.tier === "critical"), "nothing critical");
  });
}

test("the per-owner PHY oracle catches an invented or misplaced PHY on a cable card (negative control)", () => {
  const fixture = byId["cascade3-top"];
  const model = build(fixture);
  const phys = ownerPhys(fixture, model);
  const link = model.links.find((entry) => entry.lanes && entry.lanes.targetPhys.length);
  const row = T.cardFor(model, { kind: "link", id: link.id }).rows.find((entry) => entry.label === "PHYs");
  same(cableRowFaults(row, link, phys), [], "control: the card as drawn");
  const [near, far] = row.value.split(" ↔ ");
  const nearName = near.replace(/^.*? at /, "");
  // An unlabeled numeral no PHY of either end has.
  assert.ok(cableRowFaults({ ...row, value: `250 at ${nearName} ↔ ${far}` }, link, phys).length);
  // A real PHY of the far end, shown at the near end.
  const farPhy = [...phys(link.target)].find((phy) => !phys(link.source).has(phy));
  assert.ok(Number.isInteger(farPhy));
  assert.ok(cableRowFaults({ ...row, value: `${farPhy} at ${nearName} ↔ ${far}` }, link, phys).length);
  // The far side is held against the far end's own PHYs.
  assert.ok(cableRowFaults({ ...row, value: `${near} ↔ 250 at ${far.replace(/^.*? at /, "")}` }, link, phys).length);
  // Both ends of a range are held: the upper end alone is wrong.
  assert.ok(cableRowFaults({ ...row, value: `0–250 at ${nearName} ↔ ${far}` }, link, phys).length);
});

const stubsOf = (model) => model.nodes.filter((entry) => entry.neighbour || entry.stubGroup).map((entry) => entry.label);

test("a three-level cascade: each enclosure's page shows the others as stubs, in chain order, linked, without their bays", () => {
  for (const [id, own] of [["cascade3-top", 12], ["cascade3-middle", 8], ["cascade3-bottom", 6]]) {
    const model = build(byId[id]);
    same(stubsOf(model), byId[id].expect.stubs, id);
    assert.equal(model.bays.length, own, `${id}: only this enclosure's bays are drawn`);
    assert.equal(model.groups.length, 1, `${id}: one board`);
    same(model.links.filter((link) => link.lanes).map((link) => link.lanes.count), [4, 4, 4], `${id}: three x4 cables`);
    for (const stub of model.nodes.filter((entry) => entry.neighbour)) {
      assert.match(stub.neighbour.href, /^view\?enclosure=5bbb/, `${id}: ${stub.label} links to its enclosure's view`);
      assert.match(T.renderTopology(model, {}), new RegExp(`<a class="topo-node[^"]*topo-stub[^>]*href="${escapeRegExp(stub.neighbour.href)}"`), `${id}: the stub is a link`);
    }
  }
  // The Friendly Label names the neighbour where one is saved; the label where not.
  const top = build(byId["cascade3-top"]);
  same(top.nodes.filter((entry) => entry.neighbour).map((entry) => [entry.neighbour.name, entry.neighbour.disks, entry.neighbour.bays, entry.level]), [["Scratch shelf", 8, 8, 2], ["Shelf C", 4, 6, 3]]);
  // Three addresses that end alike are told apart: the short form grows.
  same(top.nodes.filter((entry) => entry.kind === "expander").map((entry) => entry.lines.join(" ").match(/…[0-9a-f]+/)[0]), ["…a00ff", "…b00ff", "…c00ff"]);
  // The neighbours are named in the expander's card.
  const middle = build(byId["cascade3-middle"]);
  const chip = middle.groups[0].chips[0];
  const rows = Object.fromEntries(T.cardFor(middle, { kind: "node", id: chip.id }).rows.map((row) => [row.label, row.value]));
  assert.equal(rows.Upstream, "Shelf A (…a00ff), level 1");
  assert.equal(rows["Cascades to"], "Shelf C (…c00ff), level 3");
});

test("one expander with two children has two stubs; with five, one stub that lists them, and an unknown enclosure is said to be not read", () => {
  const two = build(byId["fanout-2"]);
  same(stubsOf(two), ["Next in chain: Leaf 1", "Next in chain: Leaf 2"]);
  const leaf = build(byId["fanout-2-leaf"]);
  same(stubsOf(leaf), ["Reached through: Head shelf", "Elsewhere in the fabric: Leaf 2"]);
  const five = build(byId["fanout-5"]);
  same(stubsOf(five), ["Next in chain: 5 enclosures"]);
  const group = five.nodes.find((entry) => entry.stubGroup);
  same(group.stubGroup.map((entry) => entry.neighbour.name).sort(), ["Leaf 1", "Leaf 2", "Leaf 3", "Leaf 4", "enclosure not read"]);
  const card = T.cardFor(five, { kind: "node", id: group.id });
  assert.equal(card.rows.length, 5, "the card lists every member");
  const unknown = group.stubGroup.find((entry) => !entry.neighbour.known);
  assert.equal(unknown.neighbour.href, "", "an enclosure that is not read has no link");
  assert.equal(unknown.neighbour.bays, null);
  // The grouped cables keep their lanes in the group cable's card.
  const cable = five.links.find((link) => link.stubCables);
  assert.equal(T.cardFor(five, { kind: "link", id: cable.id }).rows.length, 5);
  // The checks ran on every cable before the grouping. The fifth leaf's
  // enclosure is not read, so its cascade is not confirmed to join another
  // backplane: four of five are read and as expected, the fifth not read.
  const cascades = five.checks.find((check) => check.id === "cascades");
  assert.equal(cascades.status, "not_read");
  assert.match(cascades.lines[0], /^Partial: 4 of 5 cascades read and as expected/);
  assert.match(cascades.lines.join(" "), /the backplane of an end is not read/);
});

test("two HBAs to one expander on Linux: one chip, both HBAs, and the unjoined second path is not read", () => {
  const model = build(byId["dual-domain-linux"]);
  assert.equal(model.groups[0].chips.length, 1);
  assert.equal(model.groups[0].chips[0].viaLine, "via host6 + host7, level 1");
  same(stubsOf(model), [], "the second host's row of the same expander is not a neighbour");
  assert.equal(model.links.filter((link) => link.cable).length, 2, "a cable from each HBA into the one chip");
  const byCheck = Object.fromEntries(model.checks.map((check) => [check.id, check]));
  assert.equal(byCheck.redundancy.status, "pass");
  assert.equal(byCheck.ports.status, "not_read");
  const group = byCheck.ports.disclosures.find((d) => /8 bays: .*another HBA.*one block device per bay/.test(d.summary));
  assert.ok(group, "the count and the reason for the unjoined path are visible");
  same(group.indexes.map((i) => byCheck.ports.lines[i].split(": a path via")[0]), Array.from(model.bays, (bay) => `Dual shelf: ${bay.label}: via host7`));
  assert.ok(model.bays.every((bay) => bay.ports.length === 1), "one mark per bay: the path that was joined");
});

test("an x4 port beside an x8 port to another backplane is not a finding; SATA disks are one port each and not judged for rate", () => {
  const model = build(byId["wide-x4-sata"]);
  same(model.links.filter((link) => link.lanes).map((link) => link.lanes.count).sort(), [4, 8]);
  // Not a finding: no warning or critical. sysfs does not pair the PHYs
  // across a cable, so whether each lane runs at both ends' maximum is not read.
  const lanes = model.checks.filter((check) => check.id === "lanes" || check.id.startsWith("lanes:"));
  same(lanes.map((check) => check.status), ["not_read"]);
  // Each cable's reason, and the ledger's count of cables not read.
  assert.ok(lanes[0].lines.every((line) => /which PHY pairs with which is not read|^2 of 2 cables not read$/.test(line)), lanes[0].lines.join(" | "));
  assert.ok(lanes[0].lines.includes("2 of 2 cables not read"), lanes[0].lines.join(" | "));
  const sata = model.bays.filter((bay) => bay.protocol === "SATA");
  assert.equal(sata.length, 2);
  for (const bay of sata) {
    const rate = T.cardFor(model, { kind: "port", id: bay.ports[0].key }).rows.find((row) => row.label === "Rate");
    assert.equal(rate.value, "6 Gb/s (drive maximum not read)");
    assert.ok(!rate.warn, "a disk port at 6 Gb/s is not marked");
  }
  const ports = model.checks.find((check) => check.id === "ports");
  assert.match(ports.lines[0], /2 SATA disks, one port each/);
  const row = T.renderTopology(model).split('data-topology-check="ports"')[1].split("</li>")[0];
  assert.match(row, /<summary>2 bays: .*Expected for SATA[^<]*<\/summary>[^]*Bay 02[^]*Bay 03[^]*<\/details>/);
  assert.doesNotMatch(row, /Not read for 2 bays/);
});

test("a SATA disk is noted only when it is slower than its drive, its PHY and another SATA disk on the expander", () => {
  // Per bay: [rate, drive maximum, PHY maximum], and what the second HBA reads where it differs (null: no row).
  const statuses = (id, disks, change = () => {}) => build(byId[id], 1150, (fabric) => {
    const [first, second] = fabric.nodes.filter((node) => node.kind === "expander").map((node) => node.raw);
    for (const [bay, [rate, drive, phy, other]] of Object.entries(disks)) {
      const { metrics } = fabric.traces.find((trace) => trace.id === `bay:${bay}`);
      metrics.drive_maximum_link_rate = drive && `${drive}.0 Gb/s`;
      for (const path of [...metrics.path_states, ...metrics.sas_transport_ports]) Object.assign(path, { transport_protocol: "SATA", target_port_protocol: "STP" });
      for (const [raw, value] of id === "wide-x4-sata" ? [[first, rate]] : [[first, rate], [second, other === undefined ? rate : other]]) {
        if (value === null) raw.phys = raw.phys.filter((row) => row.phy !== Number(bay));
        else Object.assign(raw.phys.find((row) => row.phy === Number(bay)), { negotiated_rate_gbps: value, maximum_rate_gbps: phy });
      }
    }
    change(fabric);
    return fabric;
  }).checks.filter((check) => check.id.startsWith("port-rates")).map((check) => check.status);
  const one = (disks) => statuses("wide-x4-sata", disks);
  same(one({ 2: [3, 6, 12], 3: [6, 6, 12] }), ["warning"]);
  same(one({ 2: [3, 6, 12], 3: [6, null, 12] }), ["warning", "not_read"], "the neighbour's own maximum is not needed");
  same(one({ 2: [6, 6, 12], 3: [6, 6, 12] }), ["pass"], "6 Gb/s disks behind a 12 Gb/s expander");
  same(one({ 2: [3, 3, 12], 3: [6, 6, 12] }), ["pass"], "an older drive");
  same(one({ 2: [3, 6, 3], 3: [6, 6, 12] }), ["pass"], "a PHY limited to 3 Gb/s");
  same(one({ 2: [3, 6, 12], 3: [3, 6, 12] }), ["pass"], "every SATA disk at the same rate");
  same(one({ 2: [3, null, 12], 3: [6, 6, 12] }), ["not_read"], "a drive maximum not read");
  same(one({ 2: [6, 6, null], 3: [6, 6, 12] }), ["pass"], "a disk at its own maximum needs no PHY maximum");
  same(one({ 2: [3, 6, null], 3: [6, 6, 12] }), ["not_read"], "a slower disk does");
  same(one({ 2: [3, null, 12], 3: [6, null, 12] }), [], "nothing to compare: no check at all");
  // Two HBAs read the same expander.
  const two = (disks, change) => statuses("dual-domain-linux", disks, change);
  same(two({ 0: [3, 6, 12], 1: [6, 6, 12] }), ["warning"]);
  same(two({ 0: [3, 6, 12], 1: [3, 6, 12, 6] }), ["not_read"], "a neighbour whose readings disagree proves nothing");
  same(two({ 0: [3, 6, 12], 1: [3, 6, 12, 6], 2: [6, 6, 12] }), ["warning", "not_read"], "nor does it hide a slow disk");
  same(two({ 0: [3, 6, 12, null], 1: [6, 6, 12] }), ["not_read"], "a disk one HBA has no reading for");
  same(two({ 0: [3, 6, 12] }), ["not_read"], "no SATA disk beside it");
  const secondPath = (fabric) => {
    const { metrics } = fabric.traces.find((trace) => trace.id === "bay:0");
    const path = { ...metrics.sas_transport_ports[0], controller: "host7", member_device_name: "zda0b" };
    metrics.sas_transport_ports.push(path);
    metrics.path_states.push(path);
  };
  same(two({ 0: [3, 6, 12], 1: [6, 6, 12] }, secondPath), ["pass"], "a SATA disk with two paths is not compared");
  same(two({ 0: [3, 6, 12], 1: [3, 6, 12], 2: [3, 6, 12] }, secondPath), ["pass"], "nor does it stand in the way of the others");
});

for (const mode of ["unread", "warning"]) {
  test(`a single expected SATA path is a muted note beside ${mode} evidence`, () => {
    const model = build(byId["wide-x4-sata"], 1150, (fabric) => {
      fabric.nodes.find((n) => n.id === "bay:3").metrics.present = false;
      const disk = fabric.traces.find((t) => t.id === "bay:0").metrics;
      disk.path_states = [];
      if (mode === "unread") disk.sas_transport_ports = [];
      else disk.sas_transport_ports.push({ ...disk.sas_transport_ports[0] });
      return fabric;
    });
    const html = T.renderTopology(model);
    const row = html.split('data-topology-check="ports"')[1]?.split("</li>")[0] || "";
    if (mode === "warning") {
      assert.match(row, /WARNING[\s\S]*Bay 00: two paths via/);
      assert.doesNotMatch(row, /Expected for SATA/);
    } else assert.match(row, /NOT READ[\s\S]*1 of 6 bays not read/);
    assert.match(html, /<span class="fabric-topology-check-note">x4 shelf: Bay 02: SATA:[^<]+Expected for SATA/);
  });
}

test("an expander with no SES device: no enclosure is drawn or named, the disks hang off the expander", () => {
  const model = build(byId["no-ses"]);
  assert.equal(model.physical, null);
  assert.ok(model.links.some((link) => link.bundle && model.nodeById.get(link.source)?.kind === "expander"), "a bundle from the expander to its bays");
  assert.equal(model.bays.length, 4);
  assert.ok(model.bays.every((bay) => bay.ports.length === 1 && bay.ports[0].phy), "each disk on its expander PHY");
  assert.equal(model.checks.length, 0, "no wiring check without an enclosure to check");
  assert.ok(!model.tiers.some((tier) => /read complete/.test(tier.note)), "no claim that the enclosure read was complete");
});

test("an enclosure with no layout rows is drawn in bay order and says so; its expander still counts", () => {
  const model = build(byId["no-layout"]);
  assert.ok(model.groups.every((group) => !group.rows), "no rows are made up");
  assert.ok(model.notices.some((notice) => /no layout rows/.test(notice)));
  assert.equal(model.checks.find((check) => check.id === "redundancy").status, "pass");
});

test("unknown vendor, model, firmware and enclosure label: nothing is filled in", () => {
  const model = build(byId["unknown-strings"]);
  const hba = model.nodes.find((entry) => entry.kind === "controller");
  same(hba.lines, ["host8", "SAS …0801", "4 of 8 PHYs linked", "PHYs 0–3"]);
  const chip = model.groups[0].chips[0];
  same(chip.lines, ["Expander …9c9c", "via host8, level 1", "5def000000009c9c", "10 of 20 PHYs linked"]);
  const card = Object.fromEntries(T.cardFor(model, { kind: "node", id: hba.id }).rows.map((row) => [row.label, row.value]));
  assert.equal(card.Board, "not read");
  assert.equal(card.Firmware, "not read");
  // A PHY whose counters sysfs did not return is not read, not zero.
  assert.equal(model.checks.find((check) => check.id === "cable-errors").status, "not_read");
});

test("a silent peer fixture cannot add a head without the per-head backend contract", () => {
  const model = build(byId["pair-standby-silent"]);
  // Per-head collection/aggregation is deliberately deferred to #1481.
  assert.equal(model.shared, null);
  assert.equal(model.groups.length, 1);
  assert.equal(model.bays.length, 8);
  assert.ok(!model.nodes.some((entry) => entry.label === "node-b" || entry.peer));
  assert.ok(!model.checks.some((check) => check.status === "warning" || check.status === "critical"));
});

test("an empty, host-less or incomplete survey: the view is the SES view it was", () => {
  const model = build(byId["empty-survey"]);
  assert.equal(model.transport, null);
  assert.ok(model.tiers.some((tier) => tier.state === "not_collected"));
  assert.ok(!model.transportNote);
  assert.ok(model.checks.every((check) => check.status !== "critical" && check.status !== "warning"));
});

test("an older payload without the host-wide port census: every fixture still renders, and nothing is inferred", () => {
  for (const fixture of fixtures.filter((item) => item.transport)) {
    const model = build(fixture, 1150, (fabric) => {
      delete fabric.raw.sas_transport_ports;
      return fabric;
    });
    const { texts } = everyText(model);
    assert.ok(!texts.some((text) => /\binferred\b/i.test(text)), `${fixture.id}: nothing is called inferred`);
    assert.ok(model.links.filter((link) => link.lanes).every((link) => !link.lanes.targetPhys.length), `${fixture.id}: no far-end PHYs`);
    for (const stub of model.nodes.filter((entry) => entry.neighbour)) assert.equal(stub.neighbour.disks, null, `${fixture.id}: a stub's disks are not read without the port list`);
  }
});

test("a far end the port census only lets the page infer is called inferred on its line, its name, its card and its inspector", () => {
  let inferred = 0;
  for (const fixture of fixtures.filter((item) => item.transport)) {
    const model = build(fixture);
    const html = T.renderTopology(model, {});
    for (const link of model.links.filter((item) => item.lanes?.targetBasis === "inferred")) {
      inferred += 1;
      const ref = { kind: "link", id: link.id };
      assert.match(link.labelLines.join(" "), /↔ PHY [0-9–, ]+ inferred$/, `${fixture.id}: ${link.id} line label`);
      const named = [...html.matchAll(/<g class="topo-link-label[^>]*data-topo-link="([^"]*)" aria-label="([^"]*)"/g)].find((match) => decode(match[1]) === link.id);
      assert.ok(named, `${fixture.id}: ${link.id} is drawn with a name`);
      assert.match(decode(named[2]), /\(far end inferred\)/, `${fixture.id}: ${link.id} accessible name`);
      const card = T.cardFor(model, ref);
      assert.match(card.rows.find((row) => row.label === "Far end").value, /^inferred: /, `${fixture.id}: ${link.id} card`);
      assert.match(decode(T.detailFor(model, ref).html), /\binferred\b/, `${fixture.id}: ${link.id} inspector`);
    }
  }
  assert.ok(inferred > 10, `${inferred} inferred far ends checked`);
});

test("control: the checks above can fail. A page held against another fixture's contents is caught", () => {
  const { texts } = everyText(build(byId["wide-x4-sata"]));
  const other = known(byId["no-ses"]);
  const strangers = { phys: 0, addresses: 0 };
  for (const text of texts) {
    for (const found of text.matchAll(/PHYs? ((?:[0-9]+(?:–[0-9]+)?(?:, | \| )?)+)/g)) for (const number of found[1].match(/[0-9]+/g)) if (!other.phys.has(Number(number))) strangers.phys += 1;
    for (const found of text.match(/[0-9a-f]{16}/g) || []) if (!other.all.includes(found)) strangers.addresses += 1;
  }
  assert.ok(strangers.phys > 20 && strangers.addresses > 20, JSON.stringify(strangers));
  // And a captured system's word is caught where one is put.
  assert.ok(OURS.test("Expander of a Supermicro shelf") && OURS.test("via mpr0") && !OURS.test("via host6, ACME EXP-36"));
});
