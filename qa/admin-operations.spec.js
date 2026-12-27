const { test, expect } = require("@playwright/test");

const browserErrors = new WeakMap();

test.use({
  baseURL: process.env.PLAYWRIGHT_ADMIN_BASE_URL || "http://127.0.0.1:8082",
});

async function gotoAdmin(page) {
  await page.goto("/", { waitUntil: "domcontentloaded" });
  await expect(page.getByRole("heading", { level: 1, name: "Admin", exact: true })).toBeVisible();
  await expect(page.locator("#backup-path-list")).toBeVisible();
  await expect(page.locator("#debug-path-list")).toBeVisible();
}

// The clean-room service has no socket, while Release fixture QA mounts one.
// Override /api/admin/state runtime so each test exercises its intended mode.
async function showRuntime(page, runtime = { mode: "docker", available: true, containers: [] }) {
  await page.route("**/api/admin/state", async (route) => {
    try {
      const response = await route.fetch();
      const state = await response.json();
      await route.fulfill({ response, json: { ...state, runtime } });
    } catch {
      // Ignore teardown disposal from an in-flight post-restore refresh.
    }
  });
  await page.locator("#refresh-state-button").click();
  await expect(page.locator("#admin-status-banner")).toContainText("Refreshed.");
}

test.beforeEach(async ({ page }) => {
  const errors = [];
  browserErrors.set(page, errors);
  page.on("console", (message) => {
    if (message.type() === "error") {
      errors.push(`console:${message.text()}`);
    }
  });
  page.on("pageerror", (error) => {
    errors.push(`page:${error.message}`);
  });
});

test.afterEach(async ({ page }) => {
  expect(browserErrors.get(page) || []).toEqual([]);
});

test.describe("admin sidecar smoke", () => {
  test("operations view exposes backup, debug, and demo-builder controls", async ({ page }) => {
    await gotoAdmin(page);

    await expect(page.locator("#backup-path-summary")).toHaveText(/\d+ of \d+ selected\./);
    await expect(page.locator("#debug-path-summary")).toContainText("disabled while secrets scrub is on");
    await expect(page.locator("#debug-scrub-secrets-toggle")).toBeVisible();
    await expect(page.locator("#debug-scrub-identifiers-toggle")).toBeVisible();
    await expect(page.locator("#setup-create-demo-button")).toBeVisible();
    await expect(page.locator("#setup-result")).toContainText(
      "Saved systems appear after the main UI next handles a page or API request."
    );
  });

  test("locked full-backup pills force encrypted portable export", async ({ page }) => {
    await gotoAdmin(page);

    const lockedPills = page.locator("#backup-path-list .path-pill.is-locked");
    expect(await lockedPills.count()).toBeGreaterThan(0);

    const lockedPill = lockedPills.first();
    const selectedBefore = await page.locator("#backup-path-list .path-pill.is-selected").count();

    await lockedPill.click();

    await expect(lockedPill).toHaveClass(/is-selected/);
    await expect(page.locator("#backup-encrypt-toggle")).toBeChecked();
    await expect(page.locator("#backup-encrypt-toggle")).toBeDisabled();
    await expect(page.locator("#backup-path-summary")).toContainText(
      `${selectedBefore + 1} of`
    );

    // #397: an encrypted FULL backup with history defaults to tar.zst (TJBENC02)
    // and keeps 7z selectable; without history the locked selection forces 7z.
    const historyPill = page.locator('#backup-path-list .path-pill[data-path-key="history_db"]');
    if (!(await historyPill.getAttribute("class")).includes("is-selected")) {
      await historyPill.click();
    }
    await expect(historyPill).toHaveClass(/is-selected/);
    await expect(page.locator("#backup-packaging")).toHaveValue("tar.zst");
    await expect(page.locator("#backup-packaging")).toBeEnabled();
    await page.locator("#backup-packaging").selectOption("7z");
    await expect(page.locator("#backup-packaging")).toHaveValue("7z");

    await historyPill.click();
    await expect(historyPill).not.toHaveClass(/is-selected/);
    await expect(page.locator("#backup-packaging")).toHaveValue("7z");
    await expect(page.locator("#backup-packaging")).toBeDisabled();
  });

  test("split debug scrub controls gate locked debug paths", async ({ page }) => {
    await gotoAdmin(page);

    const secretsToggle = page.locator("#debug-scrub-secrets-toggle");
    const identifiersToggle = page.locator("#debug-scrub-identifiers-toggle");
    const lockedPill = page.locator("#debug-path-list .path-pill.is-locked").first();

    await expect(secretsToggle).toBeChecked();
    await expect(identifiersToggle).toBeChecked();
    await expect(lockedPill).toBeDisabled();
    await expect(page.locator("#debug-path-summary")).toContainText("disabled while secrets scrub is on");

    await secretsToggle.uncheck();

    await expect(lockedPill).toBeEnabled();
    await expect(page.locator("#debug-path-summary")).not.toContainText(
      "disabled while secrets scrub is on"
    );

    await lockedPill.click();

    await expect(lockedPill).toHaveClass(/is-selected/);
    await expect(page.locator("#debug-encrypt-toggle")).toBeChecked();
    await expect(page.locator("#debug-encrypt-toggle")).toBeDisabled();
    await expect(page.locator("#debug-packaging")).toHaveValue("7z");
  });

  test("Proxmox cluster setup shows the token ID and pin, not host access or bay controls", async ({ page }) => {
    await gotoAdmin(page);
    for (const width of [1440, 3840]) {
      await page.setViewportSize({ width, height: 1080 });
      await page.locator("#setup-platform").selectOption("proxmox");
      await expect(page.getByLabel("Read-only token ID")).toBeVisible();
      await expect(page.getByLabel(/Leaf certificate SHA-256/)).toBeVisible();
      await expect(page.locator("#setup-create-button")).toBeVisible();
      for (const id of ["setup-api-key", "setup-api-password", "setup-ssh-enabled", "setup-bmc-enabled", "setup-profile"]) {
        await expect(page.locator(`#${id}`)).toBeHidden();
      }
      await page.locator("#setup-platform").selectOption("core");
      await expect(page.locator("#setup-proxmox-token-id")).toBeHidden();
      await expect(page.locator("#setup-api-key")).toBeVisible();
    }
  });

  test("ESXi setup guidance disables the Linux bootstrap path", async ({ page }) => {
    await gotoAdmin(page);

    const resetButton = page.locator("#existing-system-reset-button");
    if (await resetButton.isEnabled()) {
      await resetButton.click();
    }
    await page.locator("#setup-platform").selectOption("esxi");
    await page.locator("#setup-ssh-enabled").check();

    await expect(page.locator("#setup-platform-help")).toContainText("host-managed");
    await expect(page.locator("#setup-platform-help")).toContainText("StorCLI");
    await expect(page.locator("#setup-platform-help")).toContainText("BMC");
    await expect(page.locator("#setup-ssh-user")).toHaveValue("root");
    await expect(page.locator("#setup-ssh-sudo-password-field")).toBeHidden();
    await expect(page.locator("#setup-bootstrap-enabled")).toBeDisabled();
    await expect(page.locator("#setup-bootstrap-result")).toContainText(
      "does not use the one-time Linux service-account bootstrap"
    );
    await expect(page.locator("#setup-bootstrap-sudoers-preview")).toContainText(
      "does not use the Linux sudoers/bootstrap flow"
    );
    await expect(page.locator("#setup-bootstrap-details")).not.toHaveAttribute("open", /.*/);
    await expect(page.locator("#setup-ha-toggle")).toBeHidden();
    await page.locator("#setup-ssh-commands-details > summary").click();
    await page.locator("#setup-load-recommended-button").click();
    await expect(page.locator("#setup-ssh-commands")).toHaveValue(/\/opt\/lsi\/storcli64\/storcli64 \/c0\/eall\/sall show all J/);
  });

  test("manual SSH and BMC fields do not resurrect connection defaults", async ({ page }) => {
    await gotoAdmin(page);

    const sshEnabled = page.locator("#setup-ssh-enabled");
    const sshUser = page.locator("#setup-ssh-user");
    await sshEnabled.check();
    await expect(sshUser).toHaveValue("jbodmap");
    await sshUser.fill("");
    await sshEnabled.uncheck();
    await sshEnabled.check();
    await expect(sshUser).toHaveValue("");

    await page.locator("#setup-truenas-host").fill("https://api.example.test");
    await page.locator("#setup-bmc-enabled").check();
    await expect(page.locator("#setup-bmc-host")).toHaveValue("");
  });

  test("admin view and profile controls are keyboard operable with visible focus", async ({ page }) => {
    await gotoAdmin(page);

    const builderButton = page.locator('[data-admin-view-button="builder"]');
    await builderButton.focus();
    await page.keyboard.press("Enter");
    await expect(page.locator('[data-admin-view-panel="builder"]')).toBeVisible();

    const profileCard = page.locator("#profile-catalog .profile-card").nth(1);
    await expect(profileCard).toBeVisible();
    await profileCard.focus();
    await expect.poll(() => profileCard.evaluate((element) => {
      const style = getComputedStyle(element);
      return `${style.outlineStyle}:${style.outlineWidth}`;
    })).not.toBe("none:0px");
    await page.keyboard.press("Enter");
    await expect(profileCard).toHaveAttribute("aria-pressed", "true");
    await expect(profileCard).toBeFocused();

    const operationsButton = page.locator('[data-admin-view-button="operations"]');
    await operationsButton.focus();
    await page.keyboard.press("Space");
    await expect(page.locator('[data-admin-view-panel="operations"]')).toBeVisible();
  });

  async function expectTopLoaderPreviewGeometry(selector, page) {
    const previewGrid = page.locator(selector);
    await expect(previewGrid).toHaveAttribute("data-face-style", "top-loader");
    await expect(previewGrid).toHaveAttribute("data-layout-mode", /top-loader/);
    await expect(previewGrid).toHaveAttribute("data-layout-rows", "4");
    await expect(page.locator(`${selector} .profile-preview-row.is-flat-grouped`)).toHaveCount(4);
    await expect(page.locator(`${selector} .profile-preview-divider`)).toHaveCount(8);
  }

  test("admin previews keep top-loader row group geometry", async ({ page }) => {
    // The geometry fixture has no appliance. Adding its layout also lists drive candidates.
    await page.route("**/api/admin/storage-views/candidates?*", route => route.fulfill({
      json: { ok: true, system_id: new URL(route.request().url()).searchParams.get("system_id"), candidates: [] },
    }));
    await gotoAdmin(page);

    const topLoaderOption = page.locator('#setup-profile option[value="supermicro-cse-946-top-60"]');
    await expect(topLoaderOption).toHaveCount(1);

    await page.locator("#setup-profile").selectOption("supermicro-cse-946-top-60");

    await expectTopLoaderPreviewGeometry("#profile-preview-grid", page);

    await page.locator('[data-admin-view-button="builder"]').click();
    await page.locator("#profile-builder-load-button").click();

    await expectTopLoaderPreviewGeometry("#profile-builder-preview-grid", page);

    await page.locator('[data-admin-view-button="operations"]').click();

    const topLoaderAddOption = page.locator(
      '#setup-storage-view-template option[value="profile:supermicro-cse-946-top-60"]'
    );
    await expect(topLoaderAddOption).toHaveCount(1);

    await page.locator("#setup-storage-view-template").selectOption("profile:supermicro-cse-946-top-60");
    await page.locator("#setup-storage-view-add-button").click();

    await expectTopLoaderPreviewGeometry("#setup-storage-view-preview-grid", page);
  });

  test("restart choices and failed timing drafts survive refresh", async ({ page }) => {
    await gotoAdmin(page);
    await showRuntime(page);
    await expect(page.locator("#runtime-detail")).toContainText("Container controls are available.");
    for (const prefix of ["backup-export", "backup-import", "debug-export"]) {
      const stop = page.locator(`#${prefix}-stop-toggle`);
      const restart = page.locator(`#${prefix}-restart-toggle`);
      await stop.uncheck();
      await expect(restart).toBeChecked();
      await expect(restart).toBeDisabled();
      await stop.check();
      await expect(restart).toBeChecked();
      await restart.uncheck();
      await stop.uncheck();
      await stop.check();
      await expect(restart).not.toBeChecked();
    }
    const field = page.locator('input[data-runtime-behavior-key]:enabled').first();
    await field.fill("99");
    await field.focus();
    await page.route("**/api/admin/runtime-behavior", route => route.fulfill({status: 200, contentType: "text/html", body: "<h1>Synthetic gateway response</h1>"}));
    await page.locator("#runtime-behavior-save-button").click();
    await expect(page.locator("#runtime-behavior-result")).toContainText("save outcome is unknown");
    await expect(page.locator("#runtime-behavior-result")).toContainText("may already have been saved");
    await expect(page.locator("#runtime-behavior-result")).not.toContainText(/retry/i);
    await expect(field).toHaveValue("99");
    await field.focus();
    await page.locator("#refresh-state-button").evaluate(button => button.click());
    await expect(page.locator("#admin-status-banner")).toContainText("Refreshed.");
    await expect(field).toHaveValue("99");
    await expect(field).toBeFocused();
  });

  test("a slow history scan runs once per page and never holds up Refreshed.", async ({ page }) => {
    let scans = 0;
    let releaseScan;
    const scanReleased = new Promise(resolve => {
      releaseScan = resolve;
    });
    await page.route("**/api/admin/history/orphaned", async route => {
      scans += 1;
      await scanReleased;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ ok: true, orphaned_systems: [], valid_system_ids: [], purge_preview_token: "synthetic" }),
      });
    });
    await gotoAdmin(page);
    await expect(page.locator("#history-adopt-result")).toContainText("Scanning");
    await page.locator("#refresh-state-button").evaluate(button => button.click());
    await expect(page.locator("#admin-status-banner")).toContainText("Refreshed.", { timeout: 5_000 });
    expect(scans).toBe(1);
    releaseScan();
    await expect(page.locator("#history-adopt-result")).toContainText("No orphaned history rows");
    expect(scans).toBe(1);
  });

  test("a hot-reloaded save says applied; a restart-only save offers Restart main UI now", async ({ page }) => {
    await gotoAdmin(page);
    const field = page.locator('input[data-runtime-behavior-key]:enabled').first();
    const result = page.locator("#runtime-behavior-result");

    // A timing change is applied by the main UI itself: no restart button.
    await field.fill(String(Number(await field.inputValue()) + 1));
    await page.locator("#runtime-behavior-save-button").click();
    await expect(result).toContainText("The main UI applies it when it next handles a page or API request; no restart needed.");
    await expect(result.getByRole("button", { name: "Restart main UI now" })).toHaveCount(0);

    // A save that touched a restart-only setting: the server says so, and the
    // button runs the existing restart action and its convergence polling.
    const uiContainer = (overrides) => ({
      key: "ui", name: "truenas-jbod-ui", label: "Main UI", description: "Main UI.",
      status: "running", status_text: "Up (healthy)", running: true, health: "healthy",
      restart_required: true, lifecycle_state: "normal", lifecycle_label: "Normal",
      can_stop: true, can_start: false, can_restart: true, ...overrides,
    });
    const restartedRuntime = { available: true, detail: null, containers: [uiContainer({ restart_required: false })] };
    const restartCalls = [];
    await page.route("**/api/admin/runtime-behavior", async (route) => {
      const response = await route.fetch();
      const body = await response.json();
      await route.fulfill({
        response,
        json: {
          ...body,
          restart_required: ["ui"],
          restart_settings: ["app.public_origin"],
          detail: "Timing saved. The main UI needs a restart to apply this.",
          runtime: { available: true, detail: null, containers: [uiContainer({})] },
        },
      });
    });
    await page.route("**/api/admin/runtime/containers/ui/restart", async (route) => {
      restartCalls.push(route.request().method());
      await route.fulfill({ json: { ok: true, runtime: restartedRuntime } });
    });
    await page.route("**/api/admin/runtime", (route) => route.fulfill({ json: { ok: true, runtime: restartedRuntime } }));

    await field.fill(String(Number(await field.inputValue()) + 1));
    await page.locator("#runtime-behavior-save-button").click();
    await expect(result).toContainText("Timing saved. The main UI needs a restart to apply this.");
    const button = result.getByRole("button", { name: "Restart main UI now" });
    await expect(button).toBeVisible();
    await button.click();
    const confirmDialog = page.locator("#backup-unpaused-restore-dialog");
    await expect(confirmDialog).toBeVisible();
    await expect(page.locator("#backup-unpaused-restore-cancel")).toBeFocused();
    await expect(page.locator("#backup-unpaused-restore-risk")).toContainText("main UI and Storage Fabric");
    await page.locator("#backup-unpaused-restore-confirm").click();
    await expect(page.locator("#admin-status-banner")).toContainText("Main UI is running and healthy.");
    expect(restartCalls).toEqual(["POST"]);
  });

  test("demo creation preserves a loaded existing synthetic system", async ({ page }) => {
    test.skip(process.env.PLAYWRIGHT_ADMIN_SYNTHETIC_MUTATIONS !== "1", "Requires the isolated synthetic admin runner.");
    // The clean-room config has a top-level truenas host and no systems list,
    // so its implicit legacy system must be saved as "default" (an edit of
    // that system, so replace_existing) before any system can be added (#1227).
    const created = await page.request.post("/api/admin/system-setup", {data: {
      system_id: "default", label: "Synthetic existing system", platform: "linux",
      truenas_host: "https://synthetic.example.invalid", ssh_enabled: false, make_default: true,
      replace_existing: true,
    }});
    expect(created.ok()).toBeTruthy();
    await gotoAdmin(page);
    const before = await (await page.request.get("/api/admin/state")).json();
    const original = before.systems[0];
    expect(original).toBeTruthy();
    await page.locator("#setup-system-id").fill(original.id);
    await page.locator("#setup-system-label").fill(original.label);
    const posted = page.waitForRequest(request => request.url().endsWith("/api/admin/system-setup/demo") && request.method() === "POST");
    await page.locator("#setup-create-demo-button").click();
    const request = await posted;
    expect(request.postDataJSON().replace_existing).toBe(false);
    expect(request.postDataJSON().system_id).not.toBe(original.id);
    await expect(page.locator("#setup-result")).toContainText(/created|saved/i);
    const after = await (await page.request.get("/api/admin/state")).json();
    expect(after.systems.find(system => system.id === original.id)).toEqual(original);
    expect(after.systems.length).toBe(before.systems.length + 1);
  });
});

// Backups library (#398). The /api/admin/backups* responses are a synthetic
// fake served by page.route, so the page is exercised without real archives.
test.describe("admin backups library", () => {
  const SHA = "b".repeat(64);
  function library() {
    return {
      classes: {
        config: { enabled: true, debounce_seconds: 60, max_delay_seconds: 900, local_keep: 10, remote_keep: 20, remote_max_age_days: null, pending_changes: 0, last_run: null },
        full: { enabled: true, schedule: "0 3 * * *", next_run_at: "2026-09-25T03:00:00Z", local_keep: 3, remote_keep: 5, remote_max_age_days: 90, last_run: null },
      },
      targets: [
        { id: "offsite", label: "Offsite SFTP", provider: "sftp", transport_encrypted: true, enabled: true, last_run: { at: "2026-09-20T03:00:00Z", ok: true, detail: "" } },
        { id: "plain-ftp", label: "Lab FTP", provider: "ftp", transport_encrypted: false, enabled: true, last_run: null },
      ],
      artifacts: [
        { id: "cfg-1", backup_class: "config", location: "local", created_at: "2026-09-21T10:00:00Z", size: 2048, sha256: SHA, verified: true, restorable: true, state: "ok", preserved: false, preserve_reason: null, preserved_by: null, change_count: 1, app_version: "0.23.0" },
        { id: "full-1", backup_class: "full", location: "local", created_at: "2026-09-21T03:00:00Z", size: 1048576, sha256: SHA, verified: true, restorable: true, state: "ok", preserved: true, preserve_reason: "before upgrade", preserved_by: "admin", change_count: 0, app_version: "0.23.0" },
        { id: "full-2", backup_class: "full", location: "offsite", created_at: "2026-09-22T03:00:00Z", size: 4096, sha256: null, verified: false, restorable: false, state: "incomplete", preserved: false, change_count: 0, app_version: null },
      ],
      storage: { local: { config_bytes: 2048, full_bytes: 1048576, count: 2 }, offsite: { config_bytes: 0, full_bytes: 4096, count: 1 } },
      available: true,
      detail: null,
      running: null,
    };
  }

  async function fakeBackupApi(page) {
    const seen = [];
    await page.route(/\/api\/admin\/backups(\/|$|\?)/, async (route) => {
      const request = route.request();
      const url = new URL(request.url());
      const key = `${request.method()} ${url.pathname}`;
      seen.push({ key, search: url.search, headers: request.headers(), body: request.postData() });
      const json = (body, status = 200) => route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
      switch (key) {
        case "GET /api/admin/backups": return json(library());
        case "GET /api/admin/backups/cfg-1": return json({ ...library().artifacts[0], changes: [{ change_id: "c1", at: "2026-09-21T09:59:00Z", action: "system saved", subject: "nas-a.example.test" }] });
        case "POST /api/admin/backups/full-1/restore/inspect": return json({ ok: true, encryption_mode: "plaintext", inspection_receipt: "synthetic-receipt", aggregate_counts: { systems: 1 } });
        case "POST /api/admin/backups/full-1/restore/import": return json({ ok: true, systems: [], default_system_id: null, restored_paths: [], restored_history_database: false, stopped_containers: [], restarted_containers: [], restart_failures: {} });
        case "GET /api/admin/backups/lifecycle/plan": return json({ plan_token: "synthetic-plan", expires_at: "2026-09-24T12:00:00Z", items: [{ id: "full-2", location: "offsite", backup_class: "full", kind: "unverified", reason: "unverified for longer than grace 1d (age 2d)" }], guarded: [] });
        case "POST /api/admin/backups/lifecycle/apply": return json({ ok: true, deleted: ["full-2"], already_missing: [], failed: null, not_attempted: [] });
        case "POST /api/admin/backups/targets/plain-ftp/test": return json({ ok: true, detail: "writable", duration_ms: 12 });
        default: return json({ detail: `synthetic fake has no ${key}` }, 404);
      }
    });
    return seen;
  }

  async function openBackups(page) {
    await gotoAdmin(page);
    const tab = page.locator('[data-admin-view-button="backups"]');
    await tab.focus();
    await page.keyboard.press("Enter");
    await expect(page.locator('[data-admin-view-panel="backups"]')).toBeVisible();
    await expect(tab).toHaveAttribute("aria-pressed", "true");
    await expect(page).toHaveURL(/view=backups/);
    await expect(page.locator("#backup-library-status")).toHaveText("3 backup copies.");
  }

  test("lists copies by type with state, kept reason and unencrypted label", async ({ page }) => {
    await fakeBackupApi(page);
    await openBackups(page);

    await expect(page.locator("#backup-library-policies")).toContainText("Settings backups");
    await expect(page.locator("#backup-library-policies")).toContainText("Copies kept on targets20");
    const ftp = page.locator('#backup-library-targets tr[data-target-id="plain-ftp"]');
    await expect(ftp.locator(".backup-plain-badge")).toHaveText("Unencrypted");
    await expect(ftp).toContainText("Not used yet");
    await ftp.getByRole("button", { name: "Test" }).click();
    await expect(ftp).toContainText("Works (12 ms).");

    const incomplete = page.locator('tr[data-artifact-id="full-2"]');
    await expect(incomplete).toContainText("Incomplete, can't restore");
    await expect(incomplete.getByRole("button", { name: "Restore" })).toBeDisabled();
    await expect(page.locator('tr[data-artifact-id="full-1"]')).toContainText("Kept before upgrade");
    await expect(page.locator('tr[data-artifact-id="cfg-1"] a[data-backup-action="download"]'))
      .toHaveAttribute("href", "/api/admin/backups/cfg-1/download");
    await expect(page.locator("#backup-library-storage")).toContainText("This server");
    await expect(page.locator('[data-admin-view-panel="backups"]')).not.toContainText(/\/(?:srv|data|run|home)\//);
  });

  test("details dialog shows changes and Escape returns focus", async ({ page }) => {
    await fakeBackupApi(page);
    await openBackups(page);
    const details = page.locator('tr[data-artifact-id="cfg-1"]').getByRole("button", { name: "Details" });
    await details.focus();
    await page.keyboard.press("Enter");
    const dialog = page.getByRole("dialog", { name: "Backup details" });
    await expect(dialog).toBeVisible();
    await expect(dialog).toContainText("system saved: nas-a.example.test");
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    await expect(details).toBeFocused();
  });

  test("restore from the server inspects, confirms, then imports without an upload", async ({ page }) => {
    const seen = await fakeBackupApi(page);
    await openBackups(page);
    await showRuntime(page);
    await page.locator('tr[data-artifact-id="full-1"]').getByRole("button", { name: "Restore" }).click();
    const dialog = page.getByRole("dialog", { name: "Restore from this backup" });
    await expect(dialog.locator("#backup-restore-passphrase")).toBeFocused();
    await dialog.getByRole("button", { name: "Check backup" }).click();
    await expect(dialog).toContainText("Restoring replaces all current settings, mappings and history with this backup. Continue?");
    await expect(dialog.getByRole("button", { name: "Cancel" })).toBeFocused();
    expect(await dialog.locator(".backup-dialog-actions button").allTextContents()).toEqual(["Restore", "Cancel"]);
    expect(seen.some((call) => call.key.endsWith("/restore/import"))).toBe(false);
    await dialog.getByRole("button", { name: "Restore", exact: true }).click();
    await expect(dialog).toContainText("Restored.");
    const imported = seen.find((call) => call.key.endsWith("/restore/import"));
    expect(imported.headers["x-backup-inspection-receipt"]).toBe("synthetic-receipt");
    expect(imported.headers["x-backup-expected-encryption"]).toBe("plaintext");
    expect(imported.body).toBeNull();
    await expect(page.locator("#admin-status-banner")).toContainText("Backup restored.");
  });

  for (const runtime of [
    { mode: "kubernetes", available: false, containers: [] },
    { mode: "docker", available: false, detail: "Docker denied access to the socket. Check its permissions.", containers: [] },
  ]) {
    test(`restore without Docker control (${runtime.mode}) asks for one extra confirmation with Cancel focused`, async ({ page }) => {
      const seen = await fakeBackupApi(page);
      await openBackups(page);
      await showRuntime(page, runtime);
      const restoreBtn = page.locator('tr[data-artifact-id="full-1"]').getByRole("button", { name: "Restore" });
      await expect(restoreBtn).toBeEnabled();
      await restoreBtn.click();
      const dialog = page.getByRole("dialog", { name: "Restore from this backup" });
      await expect(dialog.locator("#backup-restore-stop")).toHaveCount(0);
      await dialog.getByRole("button", { name: "Check backup" }).click();
      await dialog.getByRole("button", { name: "Restore", exact: true }).click();
      await expect(dialog).toContainText("Admin can't pause the main UI and History here. If they write during the restore, recent readings can be lost or the restore can fail.");
      await expect(dialog.getByRole("button", { name: "Cancel" })).toBeFocused();
      expect(seen.some((call) => call.key.endsWith("/restore/import"))).toBe(false);
      const refreshed = page.waitForResponse("**/api/admin/state");
      await dialog.getByRole("button", { name: "Restore anyway" }).click();
      await refreshed;
      await expect(dialog).toContainText("Restored.");
      await expect(page.locator("#admin-status-banner")).toContainText("Backup restored.");
      const imported = seen.find((call) => call.key.endsWith("/restore/import"));
      expect(imported.search).toBe("?stop_services=false&restart_services=false&confirm_unpaused=true");
    });
  }

  test("clean up previews the plan and applies exactly its token", async ({ page }) => {
    const seen = await fakeBackupApi(page);
    await openBackups(page);
    const cleanupBtn = page.locator("#backup-library-cleanup-button");
    await cleanupBtn.click();
    const dialog = page.getByRole("dialog", { name: "Clean up old backups" });
    await expect(dialog).toContainText("never verified, and older than 1 day (it is 2 days old)");
    await expect(dialog.getByRole("button", { name: "Cancel" })).toBeFocused();
    expect(await dialog.locator(".backup-dialog-actions button").allTextContents()).toEqual(["Delete 1", "Cancel"]);
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    await expect(cleanupBtn).toBeFocused();
    expect(seen.some((call) => call.key === "POST /api/admin/backups/lifecycle/apply")).toBe(false);
    await cleanupBtn.click();
    await expect(dialog.getByRole("button", { name: "Cancel" })).toBeFocused();
    await dialog.getByRole("button", { name: "Delete 1" }).click();
    await expect(dialog).toContainText("Deleted 1 copy.");
    const applied = seen.find((call) => call.key === "POST /api/admin/backups/lifecycle/apply");
    expect(JSON.parse(applied.body)).toEqual({ plan_token: "synthetic-plan" });
  });

  test("risky container actions ask first with Cancel focused, backup messages name server contents, and disabled danger buttons stay readable", async ({ page }) => {
    const runtime = {
      available: true, detail: null,
      containers: [
        { key: "ui", name: "truenas-jbod-ui", label: "Main UI", description: "Main UI.", status: "running", status_text: "Up (healthy)", running: true, health: "healthy", lifecycle_state: "normal", lifecycle_label: "Normal", can_stop: true, can_start: false, can_restart: true },
        { key: "history", name: "truenas-jbod-history", label: "History", description: "History.", status: "running", status_text: "Up (healthy)", running: true, health: "healthy", lifecycle_state: "normal", lifecycle_label: "Normal", can_stop: true, can_start: false, can_restart: true },
      ],
    };
    const posts = [];
    await page.route("**/api/admin/runtime/containers/**", async (route) => {
      posts.push(new URL(route.request().url()).pathname);
      await route.fulfill({ json: { ok: true, runtime } });
    });
    await page.route("**/api/admin/runtime", (route) => route.fulfill({ json: { ok: true, runtime } }));
    await page.route("**/api/admin/backup/export*", (route) => route.fulfill({
      status: 200,
      headers: {
        "Content-Type": "application/octet-stream",
        "Content-Disposition": 'attachment; filename="synthetic.tar.zst"',
        "X-Backup-Packaging": "tar.zst",
        "X-Backup-Included-Groups": "config_file,profile_file",
      },
      body: Buffer.from("synthetic"),
    }));
    await gotoAdmin(page);
    await showRuntime(page, runtime);

    // Stopping a container asks first, explains impact, focuses Cancel, and Escape cancels cleanly.
    const stopHistory = page.locator('[data-runtime-action="stop"][data-container-key="history"]');
    await stopHistory.click();
    const dialog = page.locator("#backup-unpaused-restore-dialog");
    await expect(dialog).toBeVisible();
    await expect(dialog).toHaveAttribute("aria-labelledby", "backup-unpaused-restore-title");
    await expect(dialog).toHaveAttribute("aria-describedby", "backup-unpaused-restore-risk");
    await expect(page.locator("#backup-unpaused-restore-risk")).toContainText("Disk history recording and charts will pause");
    await expect(page.locator("#backup-unpaused-restore-cancel")).toBeFocused();
    expect(await dialog.locator(".backup-dialog-actions button").allTextContents()).toEqual(["Stop History", "Cancel"]);
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    await expect(stopHistory).toBeFocused();
    expect(posts).toEqual([]);

    // Export message names server-reported contents (settings only), not "Full backup" or ticked boxes.
    await page.locator("#backup-export-passphrase").fill("synthetic-test-passphrase");
    await page.locator("#backup-export-button").click();
    await expect(page.locator("#admin-status-banner")).toContainText("Backup exported as tar.zst (settings).");
    await expect(page.locator("#admin-status-banner")).not.toContainText("Full backup");

    // Disabled danger buttons look flat/muted and meet WCAG AA >= 4.5:1 text contrast.
    const contrast = await page.evaluate(() => {
      const btn = document.getElementById("backup-import-button");
      const wasDisabled = btn.disabled;
      btn.disabled = true;
      const cs = getComputedStyle(btn);
      const parseRgb = (s) => (s.match(/\d+/g) || [0, 0, 0]).slice(0, 3).map(Number);
      const lum = ([r, g, b]) => {
        const ch = (v) => { const n = v / 255; return n <= 0.03928 ? n / 12.92 : ((n + 0.055) / 1.055) ** 2.4; };
        return 0.2126 * ch(r) + 0.7152 * ch(g) + 0.0722 * ch(b);
      };
      const fg = lum(parseRgb(cs.color));
      const bg = lum(parseRgb(cs.backgroundColor));
      const ratio = (Math.max(fg, bg) + 0.05) / (Math.min(fg, bg) + 0.05);
      const bgImage = cs.backgroundImage;
      const opacity = Number(cs.opacity);
      btn.disabled = wasDisabled;
      return { ratio, bgImage, opacity };
    });
    expect(contrast.bgImage).toBe("none");
    expect(contrast.opacity).toBe(1);
    expect(contrast.ratio).toBeGreaterThanOrEqual(4.5);
  });
});
