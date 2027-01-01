"use strict";

// Table-driven check of shipped status-colour rules (#2017 / House Rule 1):
// red = fault or failed action; yellow = partial, stale or needs attention;
// blue = unknown, not read, selected or standby; green = checked and good;
// grey = empty or not supported. Reads the shipped stylesheets and templates.

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const { loadTopology } = require("./helpers/fabric_topology");

const ROOT = path.resolve(__dirname, "../..");
const FILES = {
  main: fs.readFileSync(path.join(ROOT, "app/static/style.css"), "utf8"),
  topology: fs.readFileSync(path.join(ROOT, "app/static/sas_fabric_topology.css"), "utf8"),
  admin: fs.readFileSync(path.join(ROOT, "admin_service/static/admin.css"), "utf8"),
};

function stripComments(css) {
  return css.replace(/\/\*[\s\S]*?\*\//g, "");
}

function parseTopLevelRules(css) {
  const source = stripComments(css);
  const rules = [];
  let depth = 0;
  let start = 0;
  let bodyStart = -1;
  let selector = "";
  for (let i = 0; i < source.length; i += 1) {
    const ch = source[i];
    if (ch === "{") {
      if (depth === 0) {
        selector = source.slice(start, i).trim().replace(/\s+/g, " ");
        bodyStart = i + 1;
      }
      depth += 1;
    } else if (ch === "}") {
      depth -= 1;
      if (depth === 0) {
        if (!selector.startsWith("@")) {
          const decls = {};
          for (const part of source.slice(bodyStart, i).split(";")) {
            const colon = part.indexOf(":");
            if (colon > 0) {
              decls[part.slice(0, colon).trim().toLowerCase()] = part.slice(colon + 1).trim();
            }
          }
          rules.push({ selector, selectors: splitSelectors(selector), decls });
        }
        start = i + 1;
      }
    }
  }
  return rules;
}

function splitSelectors(selectorText) {
  const out = [];
  let depth = 0;
  let start = 0;
  for (let i = 0; i < selectorText.length; i += 1) {
    const ch = selectorText[i];
    if (ch === "(" || ch === "[") depth += 1;
    else if (ch === ")" || ch === "]") depth -= 1;
    else if (ch === "," && depth === 0) {
      out.push(selectorText.slice(start, i).trim());
      start = i + 1;
    }
  }
  const tail = selectorText.slice(start).trim();
  if (tail) out.push(tail);
  return out;
}

function expandIsSelector(selector) {
  const match = /:is\(([^()]+)\)/.exec(selector);
  if (!match) return [selector];
  const prefix = selector.slice(0, match.index);
  const suffix = selector.slice(match.index + match[0].length);
  return match[1].split(",").flatMap((alt) => expandIsSelector(`${prefix}${alt.trim()}${suffix}`));
}

function parseRootVars(rules) {
  const vars = {};
  for (const rule of rules) {
    if (rule.selectors.includes(":root")) {
      for (const [k, v] of Object.entries(rule.decls)) {
        if (k.startsWith("--")) vars[k] = v;
      }
    }
  }
  return vars;
}

const PARSED = Object.fromEntries(Object.entries(FILES).map(([key, css]) => {
  const rules = parseTopLevelRules(css);
  return [key, { rules, vars: parseRootVars(rules) }];
}));
// Topology inherits :root tokens from app/static/style.css.
PARSED.topology.vars = { ...PARSED.main.vars, ...PARSED.topology.vars };

function resolveColor(raw, vars) {
  let value = String(raw || "").trim();
  for (let hop = 0; hop < 4 && value.includes("var("); hop += 1) {
    value = value.replace(/var\((--[\w-]+)(?:\s*,\s*([^)]+))?\)/g, (_, name, fb) => vars[name] || fb || "");
  }
  const hex = /#([0-9a-f]{3}|[0-9a-f]{6})\b/i.exec(value);
  if (hex) {
    const h = hex[1].length === 3 ? hex[1].split("").map((c) => c + c).join("") : hex[1];
    return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16), 1];
  }
  const rgb = /rgba?\(\s*([\d.]+)[,\s]+([\d.]+)[,\s]+([\d.]+)(?:\s*[,/]\s*([\d.]+))?\s*\)/i.exec(value);
  if (rgb) {
    return [Number(rgb[1]), Number(rgb[2]), Number(rgb[3]), rgb[4] === undefined ? 1 : Number(rgb[4])];
  }
  return null;
}

function colorFamily(rgba) {
  const [r, g, b] = rgba;
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  const delta = max - min;
  const hslSat = delta === 0 ? 0 : delta / (255 - Math.abs(max + min - 255));
  if (hslSat < 0.40 || delta <= 50) return "grey";
  let hue = 0;
  if (delta > 0) {
    if (max === r) hue = ((g - b) / delta) % 6;
    else if (max === g) hue = (b - r) / delta + 2;
    else hue = (r - g) / delta + 4;
    hue = Math.round(hue * 60);
    if (hue < 0) hue += 360;
  }
  if (hue <= 16 || hue >= 340) return "red";
  if (hue >= 17 && hue <= 37) return "orange";
  if (hue >= 38 && hue <= 68) return "yellow";
  if (hue >= 90 && hue <= 175) return "green";
  if (hue >= 176 && hue <= 245) return "blue";
  return `other(h=${hue})`;
}

function contrastRatio(fg, bg) {
  const solidFg = fg[3] < 1
    ? [fg[0] * fg[3] + bg[0] * (1 - fg[3]), fg[1] * fg[3] + bg[1] * (1 - fg[3]), fg[2] * fg[3] + bg[2] * (1 - fg[3])]
    : fg;
  const lum = ([r, g, b]) => {
    const f = (c) => {
      const s = c / 255;
      return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
    };
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b);
  };
  const [l1, l2] = [lum(solidFg), lum(bg)].sort((a, b) => b - a);
  return (l1 + 0.05) / (l2 + 0.05);
}

function declaredValue(sheetKey, targetSelector, property) {
  const { rules } = PARSED[sheetKey];
  let found = null;
  for (const rule of rules) {
    const expanded = rule.selectors.flatMap(expandIsSelector);
    if (!expanded.includes(targetSelector)) continue;
    if (property in rule.decls) {
      found = rule.decls[property];
    } else if (property === "border-left-color" && "border-left" in rule.decls) {
      found = rule.decls["border-left"];
    } else if (property === "border-left-color" && "border-color" in rule.decls) {
      found = rule.decls["border-color"];
    }
  }
  return found;
}

const BG_MAIN = [16, 22, 28, 1];
const BG_CARD = [13, 19, 25, 1];
const BG_ADMIN = [12, 21, 33, 1];

// [sheet, selector, property, expectedFamily, minContrast, bg]
const COLOUR_TABLE = [
  // 2017-1: capabilities
  ["main", '.capability-card[data-status="available"] .capability-status', "color", "green", 4.5, BG_MAIN],
  ["main", '.capability-card[data-status="partial"] .capability-status', "color", "yellow", 4.5, BG_MAIN],
  ["main", '.capability-card[data-status="unavailable"] .capability-status', "color", "yellow", 4.5, BG_MAIN],
  ["main", '.capability-card[data-status="unknown"] .capability-status', "color", "blue", 4.5, BG_MAIN],
  ["main", '.capability-card[data-status="unsupported"] .capability-status', "color", "grey", 4.5, BG_MAIN],
  // 2017-1: status text & Topology part chips
  ["main", '.status-text[data-tone="error"]', "color", "red", 4.5, BG_MAIN],
  ["main", '.status-text[data-tone="warning"]', "color", "yellow", 4.5, BG_MAIN],
  ["topology", ".fabric-topology-part.tone-ok", "border-color", "green", 3.0, BG_MAIN],
  ["topology", ".fabric-topology-part.tone-failed", "border-color", "red", 3.0, BG_MAIN],
  ["topology", ".fabric-topology-part.tone-not-read", "border-color", "blue", 3.0, BG_MAIN],
  ["topology", ".fabric-topology-part.tone-not-reported", "border-color", "blue", 3.0, BG_MAIN],
  ["topology", ".fabric-topology-part.tone-partial", "border-color", "yellow", 3.0, BG_MAIN],
  ["topology", ".fabric-topology-part.tone-stale", "border-color", "yellow", 3.0, BG_MAIN],
  ["topology", ".fabric-topology-part.tone-disabled", "border-color", "grey", 3.0, BG_MAIN],
  // 2017-1: Admin backup states (missing stays red; incomplete yellow; unsupported grey; unknown blue)
  ["admin", ".backup-state.is-missing", "color", "red", 4.5, BG_ADMIN],
  ["admin", ".backup-run-status.is-bad", "color", "red", 4.5, BG_ADMIN],
  ["admin", ".backup-state.is-incomplete", "color", "yellow", 4.5, BG_ADMIN],
  ["admin", ".backup-state.is-unsupported", "color", "grey", 4.5, BG_ADMIN],
  ["admin", ".backup-state.is-unknown", "color", "blue", 4.5, BG_ADMIN],
  // 2017-2: healthy standby/passive paths use blue across Connections, Storage Lanes, Disk Path, Topology
  ["main", ".sas-fabric-path-card.status-passive", "border-left-color", "blue", 3.0, BG_CARD],
  ["main", ".sas-fabric-path-card.status-standby", "border-left-color", "blue", 3.0, BG_CARD],
  ["main", ".sas-fabric-state-row.status-passive", "border-left-color", "blue", 3.0, BG_CARD],
  ["main", ".sas-fabric-state-row.status-standby", "border-left-color", "blue", 3.0, BG_CARD],
  ["main", ".fabric-path-card.status-passive", "border-left-color", "blue", 3.0, BG_CARD],
  ["main", ".fabric-path-card.status-standby", "border-left-color", "blue", 3.0, BG_CARD],
  ["main", ".disk-path-branch.status-passive", "border-color", "blue", 3.0, BG_CARD],
  ["main", ".disk-path-branch.status-standby", "border-color", "blue", 3.0, BG_CARD],
  ["main", ".disk-path-card.status-passive", "border-left-color", "blue", 3.0, BG_CARD],
  ["main", ".disk-path-card.status-standby", "border-left-color", "blue", 3.0, BG_CARD],
  ["main", ".fabric-state-row.status-passive", "border-left-color", "blue", 3.0, BG_CARD],
  ["main", ".fabric-state-row.status-standby", "border-left-color", "blue", 3.0, BG_CARD],
  ["main", ".fabric-path-member-card.status-passive", "border-left-color", "blue", 3.0, BG_CARD],
  ["main", ".fabric-path-member-card.status-standby", "border-left-color", "blue", 3.0, BG_CARD],
  ["topology", ".topo-path-mark.path-standby", "stroke", "blue", 3.0, BG_CARD],
  // Real faults keep red everywhere
  ["main", ".state-pill.state-fault", "color", "red", 4.5, BG_MAIN],
  ["main", ".sas-fabric-path-card.status-fail", "border-left-color", "red", 3.0, BG_CARD],
  ["main", ".fabric-path-card.status-fail", "border-left-color", "red", 3.0, BG_CARD],
  ["main", ".disk-path-card.status-fault", "border-left-color", "red", 3.0, BG_CARD],
  ["main", ".fabric-path-member-card.status-fail", "border-left-color", "red", 3.0, BG_CARD],
  // 2017-4: Unmapped pill matches orange bay token, not purple; not-read items use blue
  ["main", ".state-pill.state-unmapped", "color", "orange", 4.5, BG_MAIN],
  ["main", ".fabric-node-card.status-not-read", "border-left-color", "blue", 3.0, BG_CARD],
  ["main", ".sas-fabric-item.status-not-read", "border-left-color", "blue", 3.0, BG_CARD],
  // Topology: a failed or missing path is red, and what was not read is blue.
  ["topology", ".topo-path-mark.path-fault", "stroke", "red", 3.0, BG_CARD],
  ["topology", ".topo-path-mark.path-missing", "stroke", "red", 3.0, BG_CARD],
  ["topology", ".topo-path-mark.path-unknown", "fill", "blue", 3.0, BG_CARD],
  ["topology", ".fabric-topology-check.is-not-read .fabric-topology-check-status", "color", "blue", 4.5, BG_CARD],
  // The badge of the selected bay follows the bay.
  ["main", ".fabric-selected-bay-hero.status-fault .fabric-selected-bay-state", "color", "red", 4.5, BG_CARD],
  ["main", ".fabric-selected-bay-hero.status-unknown .fabric-selected-bay-state", "color", "blue", 4.5, BG_CARD],
  ["main", ".fabric-selected-bay-hero.status-healthy .fabric-selected-bay-state", "color", "green", 4.5, BG_CARD],
  ["admin", ".runtime-card-status.is-unknown", "color", "blue", 4.5, BG_ADMIN],
  // The border and the word of a path member agree.
  ["main", ".fabric-path-member-card.status-active", "border-left-color", "green", 3.0, BG_CARD],
  ["main", ".fabric-path-member-card.status-active > div span", "color", "green", 4.5, BG_CARD],
  ["main", ".fabric-path-member-card.status-unknown", "border-left-color", "blue", 3.0, BG_CARD],
  ["main", ".fabric-path-member-card.status-unknown > div span", "color", "blue", 4.5, BG_CARD],
  ["main", ".fabric-path-member-card.status-unmapped", "border-left-color", "orange", 3.0, BG_CARD],
  ["main", ".fabric-path-member-card.status-unmapped > div span", "color", "orange", 4.5, BG_CARD],
  ["main", ".fabric-path-member-card.status-warning", "border-left-color", "yellow", 3.0, BG_CARD],
  ["main", ".fabric-path-member-card.status-warning > div span", "color", "yellow", 4.5, BG_CARD],
  ["main", ".fabric-path-member-card.status-fail > div span", "color", "red", 4.5, BG_CARD],
];

test("shipped stylesheets follow one meaning per status colour with WCAG contrast", () => {
  for (const [sheet, selector, prop, expectedFamily, minContrast, bg] of COLOUR_TABLE) {
    const raw = declaredValue(sheet, selector, prop);
    assert.ok(raw, `${sheet}: missing ${prop} for ${selector}`);
    const rgba = resolveColor(raw, PARSED[sheet].vars);
    assert.ok(rgba, `${sheet}: could not resolve colour ${raw} for ${selector}`);
    assert.equal(colorFamily(rgba), expectedFamily, `${sheet} ${selector} ${prop} (${raw}) should be ${expectedFamily}`);
    const ratio = contrastRatio(rgba, bg);
    assert.ok(ratio >= minContrast, `${sheet} ${selector} ${prop} (${raw}) contrast ${ratio.toFixed(2)}:1 < ${minContrast}:1`);
  }
});

test("related card highlights use blue and never clobber status left borders (#2017)", () => {
  for (const selector of [
    ".sas-fabric-item.is-related:not(.is-selected)",
    ".fabric-node-card.is-related:not(.is-selected)",
    ".fabric-path-card.is-related:not(.is-selected)",
  ]) {
    const matching = PARSED.main.rules.filter((r) => r.selectors.includes(selector));
    assert.ok(matching.length > 0, `expected rule for ${selector}`);
    for (const rule of matching) {
      assert.equal(rule.decls["border-color"], undefined, `${selector} must not use border-color shorthand (clobbers status left border)`);
      assert.equal(rule.decls["border-left-color"], undefined, `${selector} must not overwrite border-left-color`);
      const top = resolveColor(rule.decls["border-top-color"], PARSED.main.vars);
      assert.ok(top, `${selector} must set border-top-color`);
      assert.equal(colorFamily(top), "blue", `${selector} related highlight must be blue, not green`);
    }
  }
});

test("write-policy sign-in notices use warning tone, not error red, in shipped templates", () => {
  const indexHtml = fs.readFileSync(path.join(ROOT, "app/templates/index.html"), "utf8");
  const fabricHtml = fs.readFileSync(path.join(ROOT, "app/templates/sas_fabric.html"), "utf8");
  const indexTag = indexHtml.match(/<p[^>]*id="write-policy-notice"[^>]*>/)?.[0] || "";
  const fabricTag = fabricHtml.match(/<p[^>]*id="fabric-write-policy-notice"[^>]*>/)?.[0] || "";
  assert.match(indexTag, /data-tone="warning"/, "index.html write-policy-notice must use warning tone");
  assert.match(fabricTag, /data-tone="warning"/, "sas_fabric.html write-policy-notice must use warning tone");
});

test("Admin non-restorable row styling does not mask backup-state colours", () => {
  const rowRule = PARSED.admin.rules.find((r) => r.selectors.some((s) => s.includes("is-not-restorable") && s.includes("td")));
  assert.ok(rowRule, "expected is-not-restorable td rule");
  assert.ok(
    rowRule.selectors.every((s) => s.includes(":not(.backup-state)")),
    "is-not-restorable td must exclude .backup-state so fault/warning/grey state colours show",
  );
});

// The words are those of app/services/disk_health.py, as the page gets them;
// tests/test_disk_health.py keeps the fixture equal to them.
function statusRule() {
  const healthWords = JSON.parse(fs.readFileSync(path.join(ROOT, "tests/fixtures/health_words.json"), "utf8"));
  const view = fs.readFileSync(path.join(ROOT, "app/static/sas_fabric_view.js"), "utf8");
  const sandbox = vm.createContext({ window: { SasFabricTopology: loadTopology(), SAS_FABRIC_BOOTSTRAP: { healthWords } } });
  vm.runInContext(view.slice(view.indexOf("  function wordStatus"), view.indexOf("  function renderBayPathMembers")), sandbox);
  return sandbox;
}

test("the worst of a path member's word and health grade decides its colour, and every colour has a style", () => {
  const rule = statusRule();
  const seen = new Set();
  for (const [state, grade, expected] of [
    ["unknown", "critical", "fail"], ["unknown", "warning", "warning"], ["unknown", "good", "active"],
    ["unknown", "not_read", "unknown"], ["rebuild", "unknown", "unknown"], ["new word", undefined, "unknown"], [null, undefined, "unknown"],
    ["unmapped", "not_read", "unmapped"], ["mapped", "not_read", "mapped"], ["empty", "not_read", "empty"],
    ["healthy", "good", "active"], ["ugood", "good", "active"], ["healthy", "not_read", "active"], ["read", undefined, "active"],
    ["online", "critical", "fail"], ["online", "warning", "warning"], ["degraded", "warning", "fail"],
    ["passive", undefined, "standby"], ["lost", undefined, "missing"],
    ["noncritical", "not_read", "unknown"], ["ok (0x02 0x00 0x00 0x00)", "unknown", "unknown"],
  ]) {
    assert.equal(rule.pathMemberStatus({ state, health_grade: grade }), expected, `${state} with grade ${grade}`);
    seen.add(expected);
  }
  assert.equal(seen.size, 9, "every status of the rule is seen here");
  for (const status of seen) {
    for (const base of [".fabric-path-member-card", ".fabric-state-row", ".fabric-selected-bay-hero"]) {
      assert.ok(declaredValue("main", `${base}.status-${status}`, "border-left-color"), `${base} has no style for ${status}`);
    }
  }
});

test("a bay with its light on and no state below it takes the colour of its health, then of its paths", () => {
  const rule = statusRule();
  const lit = (health, states, grade) => rule.bayHeroStatus("identify", { health }, states.map((state) => ({ state, health_grade: grade })), "identify");
  for (const word of ["ONLINE", "HEALTHY", "OK", "PASSED", "UGood", "Onln"]) assert.equal(lit(word, ["mapped"]), "active", word);
  for (const word of ["FAULTED", "CRITICAL", "SMART FAILED", "UBad", "Offln"]) assert.equal(lit(word, ["active"]), "fail", word);
  assert.equal(lit("Unknown", ["unknown"], "critical"), "fail");
  assert.equal(lit("ONLINE", ["online"], "warning"), "warning");
  assert.equal(lit(null, ["passive", "active"]), "active");
  assert.equal(lit(null, ["active", "fail"]), "fail");
  assert.equal(lit(null, []), "identify", "only the light is known");
  assert.equal(rule.bayHeroStatus("healthy", { health: "HEALTHY" }, [{ state: "fail" }], ""), "healthy", "the bay's own state comes first");
});
