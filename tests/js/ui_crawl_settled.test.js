"use strict";

// The crawl checks a state only once its requests are answered and what they
// changed is drawn. Admin fills its storage-view lists in the next animation
// frame; on a busy runner that frame came 1.6 s late and axe saw an empty list
// (#2112). No browser and no real clock: the test releases each frame and each
// answer of a fake page itself, and the crawler's timers are mocked.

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

// Asks for a render at load. Its first frame draws the list and sends a read;
// the answer is drawn in the frame after it. `held` keeps frames back until
// releaseFrames(); the answer comes only from answer(). A `restless` page
// sends another read, answered at once, in every frame.
class SyntheticPage extends EventEmitter {
  constructor({ held = false, restless = false } = {}) {
    super();
    Object.assign(this, { held, restless, current: "about:blank", drawn: "nothing", next: null, read: null, waiting: [], seen: [] });
  }

  url() { return this.current; }
  setDefaultTimeout() {}
  mainFrame() { return this; }
  async waitForFunction() {}
  async waitForTimeout() {}

  async goto(url) {
    this.current = url;
    this.emit("framenavigated", this);
    if (url !== "about:blank") Object.assign(this, { drawn: "nothing", next: "list", read: null });
    return { status: () => 200, headers: () => ({}) };
  }

  send() {
    const request = {
      redirectedFrom: () => null, isNavigationRequest: () => false, method: () => "GET", url: () => `${ADMIN}/api/late`,
      timing: () => ({ responseEnd: 1 }),
    };
    this.emit("request", request);
    return request;
  }

  frame() {
    if (this.next) this.drawn = this.next;
    this.next = null;
    if (this.restless) this.emit("requestfinished", this.send());
    else this.read ||= this.send();
    return true;
  }

  evaluate(script) {
    if (!String(script).includes("requestAnimationFrame")) {
      this.seen.push(["audit", this.drawn]);
      return Promise.resolve([]);
    }
    if (!this.held) return Promise.resolve(this.frame());
    return new Promise((resolve) => this.waiting.push(() => resolve(this.frame())));
  }

  releaseFrames() {
    this.held = false;
    for (const release of this.waiting.splice(0)) release();
  }

  answer() {
    this.next = "answer";
    this.emit("requestfinished", this.read);
  }
}

// Everything that can go on without a frame, an answer or a timer has run.
const idle = () => new Promise(setImmediate);

async function start(t, pageOptions, change = () => {}) {
  t.mock.timers.enable({ apis: ["setTimeout", "Date"] });
  const outDir = fs.mkdtempSync(path.join(process.env.TMPDIR || os.tmpdir(), "uic-settled-"));
  t.after(() => fs.rmSync(outDir, { recursive: true, force: true }));
  const page = new SyntheticPage(pageOptions);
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
  let record = null;
  const run = crawler.crawlState({ page: "admin", ready: null, label: "synthetic/admin", url: `${ADMIN}/` }, STATE)
    .then((result) => { record = result; });
  await idle();
  return {
    page,
    // Let mocked time pass in steps of the quiet interval until the state is done.
    async finish(limitMs) {
      const from = Date.now();
      while (!record) {
        assert.ok(Date.now() - from <= limitMs, `the state is not done after ${limitMs} ms`);
        t.mock.timers.tick(150);
        await idle();
      }
      await run;
      return record;
    },
  };
}

test("the control audit and the checks at every width see the page with its answers drawn", async (t) => {
  const { page, finish } = await start(t);
  assert.equal(page.drawn, "list");
  assert.deepEqual(page.seen, [], "nothing is read while the answer is open");
  page.answer();
  const record = await finish(3_000);
  assert.equal(record.status, "done", JSON.stringify(record.findings));
  assert.deepEqual(page.seen, [["audit", "answer"], ["checks 1600", "answer"], ["checks 3840", "answer"]]);
});

test("a page whose frames are held back is not read before they come", async (t) => {
  const { page, finish } = await start(t, { held: true }, (crawler) => {
    crawler.awaitRequests = false;
  });
  t.mock.timers.tick(10_000);
  await idle();
  assert.deepEqual([page.drawn, page.seen], ["nothing", []]);
  page.releaseFrames();
  await idle();
  assert.deepEqual(page.seen, [["audit", "list"], ["checks 1600", "list"], ["checks 3840", "list"]]);
  page.answer();
  assert.equal((await finish(3_000)).status, "done");
});

test("a live page is checked after its frames, without waiting for a slow read", async (t) => {
  const { page, finish } = await start(t, {}, (crawler) => {
    crawler.awaitRequests = false;
  });
  assert.deepEqual(page.seen, [["audit", "list"], ["checks 1600", "list"], ["checks 3840", "list"]], "the read is still open");
  page.answer();
  assert.equal((await finish(3_000)).status, "done");
});

test("a page that never stops asking is an error of its state after one overall limit", async (t) => {
  const { finish } = await start(t, { restless: true });
  const record = await finish(31_000);
  assert.equal(record.status, "error");
  assert.deepEqual(record.findings.map(({ type, severity }) => [type, severity]), [["settle-timeout", "error"]]);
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

test("control: without the wait the same page is read before it is complete", async (t) => {
  const { page, finish } = await start(t, {}, (crawler) => {
    crawler.settled = async () => {};
  });
  assert.deepEqual(page.seen[0], ["audit", "list"]);
  page.answer();
  await finish(3_000);
});
