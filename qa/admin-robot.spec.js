"use strict";

// Each row gets a fresh page and an empty store, including when run by title.
const { test, expect } = require("@playwright/test");
const { execFileSync } = require("node:child_process");
const path = require("node:path");
const { fixtureHandler } = require("./ui-crawl/transport");
const { system, scenarios } = require("./admin-robot-scenarios.json");
const target = process.env.ROBOT_TARGET || "fixture";
if (!["fixture", "fake"].includes(target)) throw new Error(`Unsupported ROBOT_TARGET: ${target}`);
const admin = "https://admin.synthetic.invalid";
const ui = "https://ui.synthetic.invalid";
const setup = "/api/admin/system-setup";
const keyPath = name => `/run/ssh/${name}`;
const fingerprint = name => `SHA256:fixture-${name}`;
const render = input => JSON.parse(execFileSync(process.env.PYTHON || "python3", ["-m", "qa.admin_robot_fixture"], {
  cwd: path.resolve(__dirname, ".."), input: JSON.stringify(input), maxBuffer: 16 * 1024 * 1024,
}));
let clean;
test.use({ serviceWorkers: "block" });
test.beforeAll(() => { if (target === "fixture") clean = render({}); });

async function fixture(page, platform) {
  const state = structuredClone(clean.state);
  const { ssh_keys: keys } = state;
  const mock = { saves: [], checks: [], installs: [], errors: [] };
  const reads = fixtureHandler({ pages: { "admin:/": clean.html }, api: {
    "admin:/api/admin/state": state, "admin:/api/admin/ssh-keys": { keys },
    "admin:/api/admin/backups": { available: true, classes: {}, targets: [], artifacts: [] },
    "admin:/api/admin/history/orphaned": { orphaned_systems: [] },
    "admin:/api/admin/history/failed-disks": { history: true, disks: [], more: false, counted: 0 },
    "admin:/api/admin/storage-views/live-enclosures": { enclosures: [] },
    "admin:/api/admin/storage-views/candidates": { candidates: [] },
  } });
  page.on("pageerror", error => mock.errors.push(error.message));
  await page.route("**/*", async route => {
    const req = route.request();
    const url = new URL(req.url());
    const method = req.method();
    const json = (body, status = 200) => route.fulfill({ status, json: body });
    if (url.origin === admin && method === "GET") return reads(route, { method, url, service: "admin" });
    if (mock.inventory && [ui, "https://synthetic.invalid"].includes(url.origin)
        && (method === "GET" || url.pathname.endsWith("/smart-batch"))) {
      return mock.inventory(route, { method, url, service: "ui" });
    }
    if (url.origin === admin && method === "POST") {
      const body = req.postDataJSON();
      switch (url.pathname) {
        case `${setup}/sudoers-preview`: return json({ content: "Synthetic preview" });
        case "/api/admin/ssh-keys/generate": {
          const name = body.name;
          const key = { name, algorithm: "ssh-ed25519", fingerprint: fingerprint(name), runtime_private_path: keyPath(name) };
          keys.push(key);
          return json({ ok: true, key, keys });
        }
        case setup: {
          mock.saves.push(body);
          const { system_id: id, label, platform, truenas_host, ssh_host, ssh_user, ssh_key_path, ssh_enabled } = body;
          const saved = { id, label, platform, truenas_host, ssh_host, ssh_user, ssh_key_path, ssh_enabled };
          state.systems = [saved];
          state.default_system_id = saved.id;
          return json({ ok: true, system: saved, systems: state.systems, updated_existing: mock.saves.length > 1 });
        }
        case `${setup}/preflight`:
        case `${setup}/bootstrap`: {
          const check = url.pathname.endsWith("/preflight");
          (check ? mock.checks : mock.installs).push(body);
          const { host, service_user } = body;
          const { code, error } = mock;
          if (error) return json({ detail: clean.guidance[error] }, 400);
          if (code) {
            const detail = clean.guidance[code] || (code === "platform_mismatch"
              ? "This host looks like TrueNAS CORE. Switch Platform to TrueNAS CORE and retry." : `${code}; exit unknown`);
            return json({ ok: false, code, detail, results: [{ host, status: "fail", code, guidance: detail }] }, check ? 200 : 400);
          }
          const linux = platform === "linux";
          const row = { host, platform, status: "pass", service_user_exists: true,
            sudo_path: linux ? "includedir" : "middleware", guidance: "Pass: SSH login\nPass: service account found" };
          if (linux) {
            Object.assign(row, { sudo_version: "1.9.9", sudo_mode: "exact" });
            row.guidance += "\nSudo 1.9.9: exact per-device rules; re-run setup after adding or replacing disks.";
          } else row.guidance += "\nPass: sudo through TrueNAS middleware";
          if (check) return json({ ok: true, detail: row.guidance, results: [row] });
          const writes = body.allow_write_commands && !linux;
          mock.grant = writes
            ? { label: "SSH sudo writes", status: "available", summary: "Bootstrap installed write permissions." }
            : { label: "SSH sudo writes", status: "unavailable", summary: "Bootstrap installed read-only permissions." };
          return json({ ok: true, results: [row], host, platform, service_user, sudo_rules_installed: true,
            key_source: `managed key ${body.service_key_name}`, authorized_keys_path: null, write_rules_installed: writes,
            write_unavailable_reason: linux && body.allow_write_commands ? "no_ses_slots" : null,
            detail: `Provisioned ${service_user} on ${host}.` + (linux ? " Identify lights are unavailable: no SES slots found." : "") });
        }
      }
    }
    mock.errors.push(`${method} ${url.pathname}`);
    return route.abort();
  });
  await page.goto(admin);
  return mock;
}

async function capture(page, name, focus) {
  const dir = process.env.ROBOT_CAPTURES;
  if (!dir || process.env.PLAYWRIGHT_PRIVATE_OUTPUT_DIR) return;
  for (const [width, height] of [[1600, 900], [1920, 1080], [3840, 2160]]) {
    await page.setViewportSize({ width, height });
    await focus.evaluate(el => el.scrollIntoView({ block: "center" }));
    await page.screenshot({ path: path.join(dir, `${name}-${width}.png`), animations: "disabled" });
  }
}

async function run(page, scenario, mock, platform) {
  const field = id => page.locator(`#setup-${id}`);
  const { action, writes = false } = scenario;
  const mode = field("ssh-key-mode");
  const picker = field("ssh-existing-key");
  const create = async name => {
    await mode.selectOption("generate");
    await field("generate-key-name").fill(name);
    await field("generate-key-button").click();
    await expect(picker).toHaveValue(name);
    await expect(field("ssh-key-help")).toContainText(fingerprint(name));
  };
  const save = async (expectedPath, index) => {
    await field("create-button").click();
    await expect.poll(() => mock.saves.length).toBe(index + 1);
    expect(mock.saves[index]).toMatchObject({ system_id: system.id, platform, ssh_enabled: true,
      ssh_host: system.host, ssh_user: system.user, ssh_key_path: expectedPath });
    await expect(field("result")).toContainText(index ? "Updated" : "Created");
    await expect(field("create-button")).toBeEnabled();
  };
  await field("platform").selectOption(platform);
  await field("ssh-enabled").check();
  if (action === "empty") {
    await mode.selectOption("reuse");
    await expect(picker).toContainText("No SSH keys found");
    await expect(page.locator("[data-existing-system-id]")).toHaveCount(0);
    return;
  }
  await field("system-label").fill("Robot system");
  await field("system-id").fill(system.id);
  if (platform === "linux") await field("ssh-host").fill(system.host);
  else await field("truenas-host").fill(system.host);
  await field("ssh-user").fill(system.user);
  if (action === "manual") {
    await mode.selectOption({ label: "Type a path" });
    await field("ssh-key-path").fill(scenario.path);
    return save(scenario.path, 0);
  }
  await create(system.key);
  if (action === "generate") return;
  if (action === "edit") await create(system.replacement);
  await mode.selectOption({ label: "Use an existing key" });
  await picker.selectOption(system.key);
  await save(keyPath(system.key), 0);
  const saved = page.locator(`[data-existing-system-id="${system.id}"]`);
  await expect(saved).toBeVisible();
  if (action === "add") return;
  if (action === "edit") {
    await saved.click();
    await expect(picker).toHaveValue(system.key);
    await picker.selectOption(system.replacement);
    await save(keyPath(system.replacement), 1);
    await saved.click();
    await expect(picker).toHaveValue(system.replacement);
    return;
  }
  await field("ssh-strict-host-key").check();
  await page.locator("#setup-bootstrap-details summary").click();
  await field("bootstrap-enabled").check();
  await field("bootstrap-password").fill("synthetic");
  await expect(field("bootstrap-install-sudo")).toBeChecked();
  await expect(field("bootstrap-allow-writes")).not.toBeChecked();
  if (writes) await field("bootstrap-allow-writes").check();
  const check = field("preflight-button");
  const install = field("bootstrap-button");
  const result = field("preflight-result");
  const outcome = field("bootstrap-result");
  const request = { host: system.host, platform, service_user: system.user, service_key_name: system.key,
    bootstrap_strict_host_key_checking: true, install_sudo_rules: true, allow_write_commands: writes };
  if (action === "check") {
    for (const code of scenario.codes || [scenario.code]) {
      mock.code = code;
      if (code === "auth_publickey_disabled") {
        await field("bootstrap-password").clear();
        await field("bootstrap-key-path").fill("/synthetic/ssh/login");
      }
      await check.click();
      await expect(result).toContainText(`${system.host} · fail (${code})`);
      await expect(result).toContainText(scenario.guidance || clean.guidance[code] || `${code}; exit unknown`);
      expect(mock.checks.at(-1)).toMatchObject(request);
      await expect(install).toBeEnabled({ enabled: Boolean(scenario.retry) });
    }
    if (scenario.recheck) {
      mock.code = null;
      await check.click();
      await expect(result).toContainText(`${system.host} · pass`);
      await expect(install).toBeEnabled();
    }
    expect(mock.installs).toHaveLength(0);
    if (scenario.code === "auth_password_disabled_scale") await capture(page, "blocked", result);
    return;
  }
  await check.click();
  await expect(result).toContainText(`${system.host} · pass`);
  await expect(result).toContainText(scenario.mode ? `${scenario.mode} per-device rules` : "TrueNAS middleware");
  expect(mock.checks).toMatchObject([request]);
  await expect(install).toBeEnabled();
  if (action === "refuse") {
    mock.code = scenario.code;
    await install.click();
    await expect(result).toContainText(`fail (${scenario.code})`);
    await expect(result).toContainText(scenario.guidance);
    await expect(outcome).toContainText("Setup blocked");
    await expect(install).toBeDisabled();
    return;
  }
  if (action === "error") {
    for (const code of scenario.codes) {
      mock.error = code;
      await install.click();
      await expect(outcome).toContainText(clean.guidance[code]);
      await expect(install).toBeEnabled();
    }
    return;
  }
  expect(action).toBe("install");
  await install.click();
  await expect(outcome).toContainText(`Provisioned ${system.user} on ${system.host}`);
  expect(mock.installs).toMatchObject([request]);
  await expect(outcome).toContainText(scenario.status === "available" ? "were granted" : "were not granted");
  if (scenario.reason === "no_ses_slots") await expect(outcome).toContainText("no SES slots found");
  await expect(field("bootstrap-password")).toHaveValue("");
  await capture(page, `setup-${scenario.reason || scenario.status}`, outcome);
  mock.inventory = fixtureHandler(render({ platform, grant: mock.grant }));
  await page.goto(ui);
  const snapshot = await page.evaluate(() => window.APP_BOOTSTRAP.snapshot);
  expect(snapshot.selected_system_platform).toBe(platform);
  expect(snapshot.selected_system_id).toBe(system.id);
  expect(snapshot.capabilities.write_rules_installed, "UI inventory: SSH sudo writes").toMatchObject({
    label: "SSH sudo writes", status: scenario.status, summary: expect.stringContaining(scenario.summary),
  });
  // The UI consumes this capability through its notice and action gating, not a standalone badge.
  if (platform !== "linux") {
    const sync = page.locator("#disk-inventory-sync-full-button");
    const notice = page.locator("#bootstrap-write-notice");
    await expect(sync).toBeVisible();
    await expect(sync).toBeEnabled({ enabled: scenario.status === "available" });
    if (writes) await expect(notice).toBeHidden();
    else await expect(notice).toContainText(scenario.summary);
    await capture(page, `inventory-${scenario.status}`, sync);
  }
}

if (target === "fake") {
  // The process owns the temporary endpoints and all credentials. No page,
  // trace, Playwright request log or operator-supplied address in this mode.
  test("Admin and UI over HTTP against disposable SSH appliances", () => {
    test.setTimeout(6 * 60_000);
    execFileSync(process.env.PYTHON || "python3", ["-m", "scripts.run_admin_robot"], {
      cwd: path.resolve(__dirname, ".."), stdio: "inherit",
    });
  });
} else for (const scenario of scenarios) {
  test(scenario.name, async ({ page }) => {
    const platform = scenario.platform || "scale";
    const mock = await fixture(page, platform);
    await run(page, scenario, mock, platform);
    expect(mock.errors).toEqual([]);
  });
}
