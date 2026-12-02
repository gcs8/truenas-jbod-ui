"use strict";

const assert = require("node:assert/strict");
const test = require("node:test");

const { normalizeCaptureState } = require("../../scripts/screenshot_capture_state.js");

// Page.evaluate runs against these browser globals in the existing fixtures.
// Start away from the origin, as after clicking an offscreen control.
test.beforeEach((t) => {
  const priorWindow = global.window;
  global.window = {
    scrollX: 7, scrollY: 102,
    scrollTo({ left, top, behavior }) {
      assert.equal(behavior, "instant");
      this.scrollX = left;
      this.scrollY = top;
    },
  };
  t.after(() => { global.window = priorWindow; });
});

test("normalizer moves the pointer away, blurs focus, and waits two frames", async () => {
  const events = [];
  const activeElement = {
    blur() {
      events.push("blur");
    },
  };
  const scrollTo = window.scrollTo.bind(window);
  window.scrollTo = (options) => {
    events.push(`scroll:${options.left},${options.top}`);
    scrollTo(options);
  };
  const priorDocument = global.document;
  const priorAnimationFrame = global.requestAnimationFrame;
  global.document = {
    activeElement,
    querySelectorAll(selector) {
      assert.equal(
        selector,
        "button:hover, a[href]:hover, input:hover, select:hover, textarea:hover, [role='button']:hover, [tabindex]:not([tabindex='-1']):hover"
      );
      events.push("hover-check");
      return [];
    },
  };
  global.requestAnimationFrame = (callback) => {
    events.push("frame");
    callback();
  };
  const page = {
    mouse: {
      async move(x, y) {
        events.push(`move:${x},${y}`);
      },
    },
    async evaluate(callback) {
      return callback();
    },
  };

  try {
    await normalizeCaptureState(page);
  } finally {
    global.document = priorDocument;
    global.requestAnimationFrame = priorAnimationFrame;
  }

  assert.deepEqual(events, ["move:0,0", "blur", "scroll:0,0", "frame", "frame", "hover-check"]);
});

test("normalizer fails if an interactive element remains hovered", async () => {
  const priorDocument = global.document;
  const priorAnimationFrame = global.requestAnimationFrame;
  global.document = {
    activeElement: null,
    querySelectorAll() {
      return [{ id: "still-hovered" }];
    },
  };
  global.requestAnimationFrame = (callback) => callback();
  const page = {
    mouse: { async move() {} },
    async evaluate(callback) {
      return callback();
    },
  };

  try {
    await assert.rejects(normalizeCaptureState(page), /interactive element remains hovered/);
  } finally {
    global.document = priorDocument;
    global.requestAnimationFrame = priorAnimationFrame;
  }
});

test("normalizer fails if a blur handler restores interactive focus after two frames", async () => {
  const priorDocument = global.document;
  const priorAnimationFrame = global.requestAnimationFrame;
  const button = {
    matches(selector) {
      return selector.includes("button");
    },
    blur() {
      global.document.activeElement = null;
      requestAnimationFrame(() => requestAnimationFrame(() => {
        global.document.activeElement = button;
      }));
    },
  };
  global.document = {
    activeElement: button,
    querySelectorAll() {
      return [];
    },
  };
  global.requestAnimationFrame = (callback) => setImmediate(callback);
  const page = {
    mouse: { async move() {} },
    async evaluate(callback) {
      return callback();
    },
  };

  try {
    await assert.rejects(normalizeCaptureState(page), /interactive element remains focused/);
  } finally {
    global.document = priorDocument;
    global.requestAnimationFrame = priorAnimationFrame;
  }
});

for (const axis of ["scrollX", "scrollY"]) {
  test(`normalizer rejects ${axis} drift on the second frame`, async (t) => {
    const priorDocument = global.document;
    const priorFrame = global.requestAnimationFrame;
    t.after(() => {
      global.document = priorDocument;
      global.requestAnimationFrame = priorFrame;
    });
    global.document = { activeElement: null, querySelectorAll: () => [] };
    let frames = 0;
    global.requestAnimationFrame = (callback) => setImmediate(() => {
      if (++frames === 2) window[axis] = 2;
      callback();
    });
    const page = { mouse: { async move() {} }, evaluate: (callback) => callback() };
    await assert.rejects(normalizeCaptureState(page), /scroll position/);
  });
}
