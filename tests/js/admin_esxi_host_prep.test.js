"use strict";

// The ESXi install in Admin: how long the page waits, and what it says afterwards (#2004).

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const { loadAdminFunctions } = require("./helpers/admin_transport.js");

const ADMIN = path.resolve(__dirname, "../../admin_service");
const SOURCE = fs.readFileSync(path.join(ADMIN, "static/admin.js"), "utf8");
const TEMPLATE = fs.readFileSync(path.join(ADMIN, "templates/index.html"), "utf8");
const HOST = "192.0.2.25";

// The page's own constant, "15 * 60 * 1000", as a number.
const TRANSFER = SOURCE.match(/const ESXI_TRANSFER_TIMEOUT_MS = ([\d* ]+);/)?.[1]
  .split("*").reduce((product, factor) => product * Number(factor), 1);

const PACKAGES = {
  chosen: { token: "a", filename: "storcli.vib", install_mode: "vib", size_bytes: 1000, created_at: "2026-12-23T00:00:00Z" },
  other: { token: "b", filename: "other.zip", install_mode: "zip", size_bytes: 2000, created_at: "2026-12-23T00:00:00Z" },
};

// The page's own functions on fields that keep only their text; `answer` stands for the install request.
function page({ left = [], answer }) {
  const field = () => ({ textContent: "", value: "", classList: { toggle() {} }, files: [] });
  const elements = Object.fromEntries(
    ["Panel", "Copy", "TempDir", "PackageSelect", "InstallButton", "UploadButton", "PickButton", "Result", "Detail", "Outcome"]
      .map((name) => [`setupEsxiHostPrep${name}`, field()])
  );
  elements.setupSshEnabled = { checked: true };
  elements.setupEsxiHostPrepPackageSelect.value = "a";
  const state = { esxiHostPrep: { staged_packages: [PACKAGES.chosen, ...left] }, selectedEsxiHostPrepToken: "a" };
  const banners = [];
  const requests = [];
  const names = [
    "currentStagedEsxiHostPrepPackages", "getSelectedEsxiHostPrepPackage", "formatRelativeAge", "describeStagedPackage",
    "describeEsxiHostPrepInstall", "showEsxiHostPrepOutcome", "renderEsxiHostPrepPackages", "syncEsxiHostPrepFields",
    "installEsxiHostPrepPackage",
  ];
  const context = loadAdminFunctions(names, {
    elements, state, ESXI_TRANSFER_TIMEOUT_MS: TRANSFER,
    platformSupportsEsxiHostPrep: () => true,
    collectEsxiHostPrepInstallPayload: () => ({ host: HOST, upload_token: "a", timeout_seconds: 120 }),
    formatBytes: (value) => `${value} B`, formatLocalTimestamp: (value) => value, escapeHtml: (value) => value,
    setBanner: (text, tone) => banners.push([text, tone]),
    refreshState: async () => { state.esxiHostPrep.staged_packages = left; },
    fetchJson: async (url, options) => { requests.push(options); return answer(); },
  });
  return { ...context, elements, state, banners, requests, text: (name) => elements[`setupEsxiHostPrep${name}`].textContent };
}

const summary = "StorCLI can see 1 controller(s) on this ESXi host.";
const result = (values, packages) => ({
  install_ok: true, detail: `Uploaded storcli.vib and completed the ESXi install command. ${summary}`,
  remote_path: "/tmp/x.vib", verification: { summary: { detail: summary } }, cleanup_result: { ok: true }, packages, ...values,
});

test("the result stays when the package is gone and while the page redraws", async () => {
  for (const left of [[], [PACKAGES.other]]) {
    const failed = "Uploaded storcli.vib, but the ESXi install command failed: ssh_command_failed; exit 1";
    for (const [values, tone, expected] of [
      [{}, "success", `${HOST}: Uploaded storcli.vib and completed the ESXi install command. ${summary} Copied to /tmp/x.vib.`],
      [{ install_ok: false, detail: failed }, "error", `${HOST}: ${failed} Copied to /tmp/x.vib. ${summary}`],
      [{ cleanup_result: { ok: false, reason: "timeout", exit_code: 255 } }, "success", /Remote cleanup failed \(timeout; exit 255\)\.$/],
    ]) {
      const p = page({ left, answer: () => result(values, left) });
      await p.installEsxiHostPrepPackage();
      p.syncEsxiHostPrepFields(); // Any later redraw of the page.
      if (expected instanceof RegExp) assert.match(p.text("Outcome"), expected);
      else assert.equal(p.text("Outcome"), expected);
      assert.equal(p.banners.at(-1)[1], tone);
      assert.equal(p.text("Result"), left.length ? "Press Install on host when you are ready." : "Upload a .zip or .vib first.");
      assert.match(p.text("Detail"), left.length ? /^other\.zip, 2000 B/ : /^$/);
    }
  }
  assert.match(TEMPLATE, /id="setup-esxi-host-prep-outcome"[^>]*role="status"/);
});

test("the page waits longer than every step on the host together", async () => {
  const p = page({ answer: () => result({}, []) });
  await p.installEsxiHostPrepPackage();
  // esxi_host_prep.py: 15 minutes for the copy; connect, clear, install, verify and clean up take a host timeout or a few each.
  assert.equal(p.requests[0].timeoutMs, (15 * 60 + 8 * 120) * 1000);
  const python = fs.readFileSync(path.join(ADMIN, "services/esxi_host_prep.py"), "utf8");
  assert.match(python, /^MAX_TRANSFER_SECONDS = 15 \* 60$/m);
  assert.match(python, /^VERIFICATION_SECONDS = 120$/m);
});

test("an install without an answer is reported as unknown, a refused one as failed", async () => {
  const unknown = Object.assign(new Error("Timed out after 31 minutes. Check that the host is reachable and try again."), {
    outcomeUnknown: true, timedOut: true,
  });
  let p = page({ answer: () => { throw unknown; } });
  await p.installEsxiHostPrepPackage();
  assert.equal(p.text("Outcome"), `It is unknown whether storcli.vib was installed on ${HOST}. Admin did not answer in time. `
    + "Check the installed software on the host before you install it again.");
  p = page({ answer: () => { throw new Error("The host refused the login."); } });
  await p.installEsxiHostPrepPackage();
  assert.equal(p.text("Outcome"), "ESXi host prep failed: The host refused the login.");
  assert.deepEqual(p.banners, [[p.text("Outcome"), "error"]]);
});
