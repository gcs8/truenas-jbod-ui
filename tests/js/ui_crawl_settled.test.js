"use strict";

// The crawl checks a state only once its requests are answered and what they
// changed is drawn. Admin fills its storage-view lists in the next animation
// frame; on a busy runner that frame came 1.6 s late and axe saw an empty list
// (#2112). No browser: a fake page holds its frames and answers back.

const assert = require("node:assert/strict");
const { EventEmitter } = require("node:events");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const test = require("node:test");

const root = path.resolve(__dirname, "..", "..");
const { Crawler } = require(path.join(root, "qa/ui-crawl/crawler"));
const { RequestGuard } = require(path.join(root, "qa/ui-crawl/guard"));
const { loadInventory } = require(path.join(root, "qa/ui-crawl/inventory"));

const ADMIN = "https://admin.synthetic.invalid";
const STATE = { id: "synthetic.state", page: "admin", safety: "read", steps: [], covers: [] };

// Asks for a render at load. Its first frame comes late and sends a read; the
// answer comes later still and is drawn in another late frame.
class LatePage extends EventEmitter {
  constructor(answerMs) {
    super();
    Object.assign(this, { answerMs, current: "about:blank", drawn: "nothing", next: null, seen: [] });
  }

  url() { return this.current; }
  setDefaultTimeout() {}
  mainFrame() { return this; }
  async waitForFunction() {}
  async waitForTimeout() {}

  async goto(url) {
    this.current = url;
    this.emit("framenavigated", this);
    if (url !== "about:blank") Object.assign(this, { drawn: "nothing", next: "list", read: false });
    return { status: () => 200, headers: () => ({}) };
  }

  async evaluate(script) {
    const source = String(script);
    if (!source.includes("requestAnimationFrame")) {
      this.seen.push([source.includes("renderedKeys") ? "audit" : "other", this.drawn]);
      return [];
    }
    await new Promise((resolve) => setTimeout(resolve, 40));
    if (this.next) {
      this.drawn = this.next;
      this.next = null;
    }
    if (!this.read) {
      this.read = true;
      const request = {
        redirectedFrom: () => null, isNavigationRequest: () => false, method: () => "GET", url: () => `${ADMIN}/api/late`,
        timing: () => ({ responseEnd: 1 }),
      };
      this.emit("request", request);
      setTimeout(() => {
        this.next = "answer";
        this.emit("requestfinished", request);
      }, this.answerMs);
    }
    return true;
  }
}

async function crawl(change = () => {}, answerMs = 60) {
  const outDir = fs.mkdtempSync(path.join(process.env.TMPDIR || os.tmpdir(), "uic-settled-"));
  try {
    const page = new LatePage(answerMs);
    const crawler = new Crawler({
      context: { newPage: async () => page }, cdpFactory: () => ({ send: async () => ({}) }), guard: new RequestGuard({ origins: { admin: ADMIN } }),
      inventory: loadInventory(), outDir, widths: [1600, 3840], fixtureMode: true, renderAudit: true, awaitRequests: true, settleMs: 0, log: () => {},
    });
    crawler.runChecks = async (width) => {
      page.seen.push([`checks ${width}`, page.drawn]);
      return { findings: [] };
    };
    crawler.capture = async () => ({ image: null, size: [0, 0], tiles: [] });
    change(crawler);
    await crawler.openPage();
    const record = await crawler.crawlState({ page: "admin", ready: null, label: "synthetic/admin", url: `${ADMIN}/` }, STATE);
    return { record, seen: page.seen };
  } finally {
    fs.rmSync(outDir, { recursive: true, force: true });
  }
}

test("the control audit and the checks at every width see the page with its answers drawn", async () => {
  const { record, seen } = await crawl();
  assert.equal(record.status, "done", JSON.stringify(record.findings));
  assert.deepEqual(seen, [["audit", "answer"], ["checks 1600", "answer"], ["checks 3840", "answer"]]);
});

test("a live page is checked after its frames, without waiting for a slow read", async () => {
  const { record, seen } = await crawl((crawler) => {
    crawler.awaitRequests = false;
  }, 2_000);
  assert.equal(record.status, "done", JSON.stringify(record.findings));
  assert.deepEqual(seen[0], ["audit", "list"]);
});

test("a page that draws no frame is an error, not a clean state", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const crawler = Object.assign(Object.create(Crawler.prototype), { page: { evaluate: () => new Promise(() => {}) } });
  const refused = assert.rejects(crawler.painted(), /drew no frame within 30000 ms/);
  t.mock.timers.tick(30_000);
  await refused;
});

test("the CI crawl of the synthetic pages waits for their requests", () => {
  const spec = fs.readFileSync(path.join(root, "qa/ui-coverage-primary-crawl.spec.js"), "utf8");
  assert.match(spec, /new Crawler\(\{[^;]*awaitRequests: true/);
});

test("control: without the wait the same page is read before it is complete", async () => {
  const { seen } = await crawl((crawler) => {
    crawler.settled = async () => {};
  });
  assert.notEqual(seen[0][1], "answer", JSON.stringify(seen));
});
