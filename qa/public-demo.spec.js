const { test, expect } = require("@playwright/test");
const fs = require("fs");
const http = require("http");
const path = require("path");
const { pathToFileURL } = require("url");

const repoRoot = path.resolve(__dirname, "..");
const CHROME_LOCALHOST_DEVTOOLS_PROBE = "/.well-known/appspecific/com.chrome.devtools.json";

function isExpectedPagesRequest(requestURL) {
  const requestPath = new URL(requestURL, "http://127.0.0.1").pathname;
  return requestPath.startsWith("/truenas-jbod-ui/")
    || requestPath === CHROME_LOCALHOST_DEVTOOLS_PROBE;
}

function resolveArtifactPath(requestedPath) {
  const artifactPath = path.isAbsolute(requestedPath)
    ? requestedPath
    : path.resolve(repoRoot, requestedPath);
  if (!fs.existsSync(artifactPath)) {
    throw new Error(`Public demo artifact does not exist: ${artifactPath}`);
  }
  return artifactPath;
}

function resolvePublicDemoArtifact() {
  if (process.env.PUBLIC_DEMO_ARTIFACT) {
    return resolveArtifactPath(process.env.PUBLIC_DEMO_ARTIFACT);
  }


  const checkedInArtifact = path.join(repoRoot, "public-demo", "index.html");
  if (fs.existsSync(checkedInArtifact)) {
    return checkedInArtifact;
  }

  throw new Error(
    "No checked-in public-demo/index.html artifact found. Set PUBLIC_DEMO_ARTIFACT "
      + "to an existing public demo artifact."
  );
}

function resolveSlotFocusArtifact() {
  if (!process.env.SLOT_FOCUS_ARTIFACT) {
    throw new Error("Set SLOT_FOCUS_ARTIFACT to a current-source synthetic snapshot.");
  }
  return resolveArtifactPath(process.env.SLOT_FOCUS_ARTIFACT);
}

// A current-source fixture must have the saved Fabric surface. The checked-in
// artifact also exercises that surface once a release has captured it.
const currentSourceDemo = Boolean(process.env.PUBLIC_DEMO_ARTIFACT)
  && path.resolve(repoRoot, process.env.PUBLIC_DEMO_ARTIFACT) !== path.resolve(repoRoot, "public-demo/index.html");
const savedFabric = currentSourceDemo
  || fs.readFileSync(resolvePublicDemoArtifact(), "utf8").includes('id="demo-storage-fabric"');
const scrollHintFollowsOverflow = fs.readFileSync(resolvePublicDemoArtifact(), "utf8").includes("scrollTileIntoShell");
for (const [width, height] of savedFabric ? [[1280, 720], [1920, 1080]] : []) {
  test(`saved Storage Fabric pages at ${width} use no network`, async ({ page }) => {
    await page.setViewportSize({ width, height });
    const requests = [], errors = [];
    const captureDir = process.env.PUBLIC_DEMO_FABRIC_SCREENSHOTS;
    const url = pathToFileURL(resolvePublicDemoArtifact()).href;
    page.on("request", request => { if (request.url() !== url) requests.push(request.url()); });
    page.on("pageerror", error => errors.push(error.message));
    await page.goto(url);
    await page.locator("#sas-fabric-toggle-button").click();
    const open = page.locator("#demo-open-fabric");
    await open.click();
    // Only controller membership was captured: no cable is drawn and the
    // uncaptured expanders read as not read, never as zero.
    await expect(page.locator("#fabric-summary-expanders")).toHaveText("not read");
    await expect(page.locator("#fabric-summary-enclosures")).toHaveText("not read");
    await expect(page.locator("#demo-storage-fabric")).toContainText("Expanders, SES enclosures, cables and PHYs were not captured.");
    for (const [mode, title, selector] of [
      ["lanes", "Storage Lanes", ".fabric-lane-board"], ["impact", "Impact Map", ".fabric-impact-card"],
      ["trace", "Physical Trace", ".fabric-trace-grid"], ["disk", "Disk Path", ".disk-path-view"],
      ["topology", "Topology", "svg.fabric-topology-svg"],
    ]) {
      await page.locator(`#fabric-mode-${mode}`).click();
      await expect(page.locator("#fabric-map-title")).toHaveText(title);
      await expect(page.locator(`#fabric-map-panel ${selector}`).first()).toBeVisible();
      await expect(page.locator("#fabric-refresh-button")).toBeDisabled();
      // No mode names an SES or expander hop that was never captured.
      await expect(page.locator("#fabric-map-panel")).not.toContainText(/Enclosure (Front|Rear)/i);
      if (mode === "disk") {
        await page.locator('#fabric-map-panel .disk-path-view [data-fabric-trace="bay:0"]').first().click();
        const hops = page.locator("#fabric-map-panel .disk-path-card").filter({
          has: page.locator(".disk-path-kind", { hasText: /^Expander \/ SES$/ }),
        });
        await expect(hops).toHaveCount(2);
        for (const hop of await hops.all()) await expect(hop.locator("strong")).toHaveText("Expander not read");
        await expect(page.locator("#fabric-map-panel .disk-path-view")).toContainText("Demo HBA 0");
        await expect(page.locator("#fabric-map-panel .disk-path-view")).toContainText("Demo HBA 1");
      }
      await expect(page.locator("#fabric-status-text")).toHaveText("This offline copy shows a saved connection map. It cannot refresh.");
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      if (captureDir) {
        await page.locator(mode === "topology" ? "svg.fabric-topology-svg" : "#fabric-map-title")
          .evaluate(el => el.scrollIntoView({ block: "start" }));
        await page.screenshot({ path: path.join(captureDir, `fabric-${width}-${mode}.png`), animations: "disabled" });
      }
    }
    await page.locator("#fabric-back-button").click();
    await expect(open).toBeFocused();
    await page.locator("#enclosure-select").selectOption("enclosure:demo-core-front");
    await expect(open).toBeHidden();
    await page.locator("#system-select").selectOption("demo-scale");
    await expect(open).toBeHidden();
    await expect(page.locator("#demo-storage-fabric")).toBeHidden();
    expect(errors).toEqual([]);
    expect(requests).toEqual([]);
  });
}

if (savedFabric) {
  // History can return to the map's fragment after another shelf was chosen.
  // The saved map belongs to the CORE top-loader alone, so it must not open then.
  test("browser Back never opens the saved map over another shelf", async ({ page }) => {
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.goto(pathToFileURL(resolvePublicDemoArtifact()).href);
    const enclosures = page.locator("#enclosure-select");
    const fabricPage = page.locator("#demo-storage-fabric");
    const enclosurePage = page.locator("body > .app-shell");
    const open = page.locator("#demo-open-fabric");
    await page.locator("#sas-fabric-toggle-button").click();
    await open.click();
    await expect(fabricPage).toBeVisible();
    await page.locator("#fabric-back-button").click();
    await expect(enclosurePage).toBeVisible();
    await enclosures.selectOption("enclosure:demo-core-front");
    await page.goBack();
    await expect(enclosures).toHaveValue("enclosure:demo-core-front");
    await expect(fabricPage).toBeHidden();
    await expect(enclosurePage).toBeVisible();
    await expect(open).toBeHidden();
    // The top-loader's map still opens from its own button afterwards.
    await enclosures.selectOption("enclosure:demo-enclosure-60");
    if (!await page.locator("#sas-fabric-panel").isVisible()) await page.locator("#sas-fabric-toggle-button").click();
    await open.click();
    await expect(fabricPage).toBeVisible();
    await expect(enclosurePage).toBeHidden();
    expect(errors).toEqual([]);
  });
}

async function startPagesServer(artifactPath) {
  const payload = fs.readFileSync(artifactPath);
  const requests = [];
  const server = http.createServer((request, response) => {
    requests.push(request.url);
    if (new URL(request.url, "http://127.0.0.1").pathname !== "/truenas-jbod-ui/") {
      response.writeHead(404);
      response.end();
      return;
    }
    response.writeHead(200, {
      "Content-Type": "text/html; charset=utf-8",
      "Content-Length": payload.length,
    });
    response.end(payload);
  });
  await new Promise((resolve, reject) => {
    server.once("error", reject);
    server.listen(0, "127.0.0.1", resolve);
  });
  const address = server.address();
  if (!address || typeof address === "string") {
    throw new Error("Pages fixture server did not bind a TCP port");
  }
  return {
    baseURL: `http://127.0.0.1:${address.port}/truenas-jbod-ui/`,
    requests,
    close: () => new Promise((resolve, reject) => server.close((error) => error ? reject(error) : resolve())),
  };
}

// #439: a saved copy hides controls it cannot use instead of showing them
// disabled. Controls inside a closed <details> or a hidden ancestor count as
// hidden, so this lists only what a visitor can actually see.
async function visibleDisabledControls(page) {
  return page.evaluate(() => Array.from(document.querySelectorAll("button, input, select, textarea"))
    .filter((control) => control.disabled || control.getAttribute("aria-disabled") === "true")
    .filter((control) => control.checkVisibility({ visibilityProperty: true }))
    .map((control) => control.id || control.name || control.textContent.trim()));
}

test("public demo static artifact is explorable without a live backend", async ({ page }) => {
  const demoPath = resolvePublicDemoArtifact();
  const consoleErrors = [];
  const outboundRequests = [];
  page.on("console", (message) => {
    if (message.type() === "error") {
      consoleErrors.push(message.text());
    }
  });
  page.on("request", (request) => {
    if (!/^(?:file|data|blob):/.test(request.url())) {
      outboundRequests.push(request.url());
    }
  });

  const demoHtml = fs.readFileSync(demoPath, "utf8");
  const multi = /^\s*preloadedDemoSystems:\s*\{/m.test(demoHtml);

  await page.goto(pathToFileURL(demoPath).href, { waitUntil: "load" });

  const selector = page.locator("#enclosure-select");
  if (multi) {
    const disclosure = page.locator(".snapshot-banner-copy");
    await expect(disclosure).toBeVisible();
    await expect(disclosure).toContainText("The project owner chose to mirror a real deployment");
    await expect(disclosure).toContainText("chassis geometry, drive models, capacities, vdev layout and known path wiring");
    await expect(disclosure).toContainText("Every identifier, name, serial, address and telemetry value is synthetic.");
  }
  await expect(page.locator(".snapshot-banner-badge")).toContainText("Demo data");
  const setupLink = page.getByRole("link", { name: "Build a new installation" });
  await expect(setupLink).toBeVisible();
  await expect(setupLink).toHaveClass(/\bsnapshot-banner-link\b/);
  await expect(setupLink).toHaveCSS("text-decoration-line", "underline");
  await expect.poll(() => setupLink.evaluate(link => {
    const color = new Option().style;
    color.color = getComputedStyle(link).getPropertyValue("--selected").trim();
    return getComputedStyle(link).color === color.color;
  })).toBe(true);
  await page.keyboard.press("Tab");
  await setupLink.focus();
  await expect(setupLink).toBeFocused();
  await expect(setupLink).toHaveCSS("outline-width", "2px");
  await expect(page.locator("#header-summary")).toContainText(multi ? "Demo 60-Bay Top Loader" : "A 60-bay JBOD with made-up disks.");
  await expect(page.locator(".snapshot-banner-meta")).toContainText("Captured");
  await expect(page.locator(".snapshot-banner-meta")).toContainText(multi ? "3 systems" : "60 bays, 2 views");
  await expect(page.locator(".snapshot-banner-about")).toContainText(multi ? "Sample history" : "1 event");
  await expect(page.locator(".snapshot-banner-about")).not.toContainText("1 events");
  await expect(page.locator(".snapshot-banner-about")).toContainText("Synthetic IDs");
  await expect(page.locator(".snapshot-banner-about")).toContainText("Source revision");
  await expect(page.locator(".snapshot-banner-about")).toContainText("Build ID");
  await expect(page.locator(".snapshot-banner-about > summary")).toContainText("About this demo");
  await expect(page.locator(".snapshot-banner-about")).not.toHaveAttribute("open", "");
  await expect(page.locator("#refresh-button")).toBeHidden();
  await expect(page.locator("#auto-refresh-field")).toBeHidden();
  await expect(page.locator("#refresh-interval-field")).toBeHidden();
  await expect(page.locator("#inventory-evidence-disclosure")).toBeHidden();
  expect(await visibleDisabledControls(page)).toEqual([]);
  await expect(page.locator(".public-demo-identity")).toHaveCount(2);
  const identities = await page.locator(".public-demo-identity").allTextContents();
  expect(identities[0]).toMatch(/^[0-9a-f]{40}$/);
  expect(identities[1]).toMatch(/^[0-9a-f]{64}$/);
  await expect(page.locator(".snapshot-banner-meta")).toContainText("7d");
  await expect(page.locator("#system-setup-button")).toHaveCount(0);
  await expect(page.locator("#export-snapshot-button")).toHaveCount(0);
  await expect(selector.locator("option:checked")).toContainText("Saved copy · Demo 60-Bay Top Loader");
  // The demo has no API (`sources.api.enabled` is false). An artifact built
  // with the platform-aware chip (#1066) says so; one built before keeps "OK".
  // Read which renderer the artifact carries, not where it is stored.
  const platformAwareChip = demoHtml.includes("function apiStatusChipState(");
  await expect(page.locator("#api-status-chip")).toHaveText(
    platformAwareChip ? "TrueNAS API: not used at capture" : "TrueNAS API: OK at capture"
  );
  await expect(page.locator("#ssh-status-chip")).toHaveText("SSH: off at capture");
  await expect(page.locator("#history-status-chip")).toHaveText("History: included");
  await expect(page.locator("#last-updated").locator("xpath=.." )).toContainText("Snapshot time");
  await expect(page.locator("#status-text")).toContainText("Offline copy. Live actions are off.");

  // The catalog build includes its capability cards and per-carrier geometry
  // whether it is a temporary fixture or the checked-in release artifact.
  if (multi) {
    const capabilitiesPanel = page.locator("#capabilities-panel");
    await expect(capabilitiesPanel).toBeVisible();
    await expect(capabilitiesPanel.locator("h2")).toHaveText("What this system supports");
    await expect(capabilitiesPanel.locator(".capability-card")).toHaveCount(3);
    await expect(capabilitiesPanel.locator(".capability-card strong")).toHaveText([
      "Bay layout",
      "SMART details",
      "Locate light",
    ]);
    const capabilityTextSizes = await capabilitiesPanel.locator(".capability-card").evaluateAll((cards) =>
      cards.flatMap((card) => Array.from(card.querySelectorAll("strong, span, p")))
        .map((node) => Number.parseFloat(getComputedStyle(node).fontSize))
    );
    expect(Math.min(...capabilityTextSizes)).toBeGreaterThanOrEqual(12);
  }

  await expect(page.locator("#sas-fabric-view-link")).toHaveCount(0);
  await page.locator("#sas-fabric-toggle-button").click();
  await expect(page.locator("#sas-fabric-panel")).toBeVisible();
  await expect(page.locator("#sas-fabric-status")).toContainText(
    "This offline copy shows a saved connection map. It cannot refresh."
  );
  await expect(page.locator("#sas-fabric-lanes")).not.toContainText(
    "This offline copy does not include the connection map."
  );
  await expect(page.locator("#sas-fabric-lanes")).not.toContainText("yet");

  // The bay grid must be the enclosure, not a flat wrapped chip list: one
  // layout per controller lane, four rows each, the 6 | 6 | 3 column groups
  // the CSE-946 profile declares, and the same edge cue the chassis prints.
  if (multi) {
    const paths = page.locator("#sas-fabric-lanes .sas-fabric-path-card");
    await expect(paths.filter({ hasText: /passive/i })).toHaveCount(1);
    await expect(page.locator("#sas-fabric-lanes .status-passive")).toHaveCount(1);
    await expect(page.locator("#sas-fabric-lanes .status-fail, #sas-fabric-lanes .status-failed")).toHaveCount(0);
  }
  const fabricLayouts = page.locator("#sas-fabric-lanes .sas-fabric-lane:not(.sas-fabric-inventory-lane) .sas-fabric-bay-layout");
  if (multi) {
    const inventory = page.locator("#sas-fabric-lanes .sas-fabric-inventory-lane");
    await expect(inventory.locator('button[data-sas-fabric-slot="58"]')).toBeVisible();
    await expect(inventory.locator('button[data-sas-fabric-slot="57"]')).toHaveCount(0);
  }
  await expect(fabricLayouts).toHaveCount(2);
  const firstLayout = fabricLayouts.first();
  await expect(firstLayout.locator(".sas-fabric-bay-row")).toHaveCount(4);
  await expect(firstLayout.locator(".sas-fabric-bay-row").first().locator(".sas-fabric-bay-group")).toHaveCount(3);
  await expect(firstLayout.locator(".sas-fabric-bay-chip")).toHaveCount(60);
  await expect(firstLayout.locator(".sas-fabric-bay-edge-label")).toHaveText("System front / latch edge");
  await expect(page.locator("#sas-fabric-lanes .sas-fabric-bay-overflow")).toHaveCount(0);

  // Both builds keep occupied and empty placeholders for bays outside a lane.
  await expect(firstLayout.locator('button.sas-fabric-bay-chip[data-sas-fabric-slot="0"]')).toHaveCount(1);
  await expect(firstLayout.locator('button.sas-fabric-bay-chip[data-sas-fabric-slot="57"]')).toHaveCount(multi ? 1 : 0);
  await expect(firstLayout.locator("span.sas-fabric-bay-chip.is-outside")).not.toHaveCount(0);
  await expect(firstLayout.locator("span.sas-fabric-bay-chip.is-empty")).not.toHaveCount(0);

  // Bay 00 is the bottom-left tile on the Enclosure tab; it must also be the
  // bottom-left cell of the fabric grid.
  const lastRowFirstChip = firstLayout
    .locator(".sas-fabric-bay-row")
    .last()
    .locator(".sas-fabric-bay-chip")
    .first();
  await expect(lastRowFirstChip).toHaveText("00");
  const firstRowFirstChip = firstLayout
    .locator(".sas-fabric-bay-row")
    .first()
    .locator(".sas-fabric-bay-chip")
    .first();
  await expect(firstRowFirstChip).toHaveText("45");

  await expect(page.locator("#sas-fabric-inspector-body")).not.toContainText(
    "No Storage Fabric payload is included in this snapshot."
  );

  await expect(selector).toBeEnabled();
  await expect(page.locator("#chassis-shell")).toHaveAttribute("data-face-style", "top-loader");
  await expect(page.locator("#slot-grid .row-slots-flat-grouped")).toHaveCount(4);
  await expect(page.locator("#slot-grid .slot-tile.selected")).toHaveCount(0);
  await expect(page.locator("#detail-empty")).toContainText("Select a slot tile");
  await page.locator('#slot-grid .slot-tile[data-slot="57"]').click();
  if (multi) {
    const inspector = page.locator("#sas-fabric-inspector-body");
    await expect(page.locator("#sas-fabric-inspector-title")).toHaveText("Selected Bay");
    await expect(inspector.getByText("Bay 57", { exact: true }).and(inspector.locator(".kv-value"))).toHaveCount(1);
    await expect(inspector.locator(".sas-fabric-state-row")).toHaveCount(2);
    for (const [controller, state] of [["demo-hba-0", "passive"], ["demo-hba-1", "active"]]) {
      await expect(inspector.locator(`.sas-fabric-state-row.status-${state} span`)).toHaveText(controller);
      await expect(page.locator(`#sas-fabric-lanes [data-sas-fabric-node="controller:${controller}"]`)).toHaveClass(/is-related/);
    }
  }
  await expect(page.locator("#detail-kv-grid")).toContainText(multi ? "SAMSUNG MZILT3T8HALS/007" : "Demo Flash SSD 4TB");
  await expect(page.locator("#detail-kv-grid")).toContainText("DEMO-SN-CORE-0057");
  await expect(page.locator("#detail-kv-grid")).toContainText("mirror-8");
  await expect(page.locator("#multipath-context")).toContainText(multi ? "Active HBA" : "when the copy was saved");
  await expect(page.locator("#multipath-context")).not.toContainText("currently");
  await page.locator("#history-toggle-button").click();
  await expect(page.locator("#history-metric-grid")).toContainText("Temperature");
  await page.locator("#heatmap-toggle-button").click();
  await page.locator("#heatmap-metric-select").selectOption("temperature_c");
  await page.locator("#heatmap-playback-select").selectOption("timeline");
  const scrubSlider = page.locator("#heatmap-scrub-slider");
  await expect(scrubSlider).toBeEnabled();
  const scrubTarget = await scrubSlider.evaluate((slider) => Math.floor(Number(slider.max) / 2));
  await scrubSlider.evaluate((slider, value) => {
    slider.value = String(value);
    slider.dispatchEvent(new Event("input", { bubbles: true }));
  }, scrubTarget);
  await expect(page.locator("#heatmap-scrub-value")).toContainText("/");
  await expect(page.locator('#slot-grid .slot-tile[data-slot="57"] .slot-heatmap-value')).toBeVisible();
  await page.locator("#heatmap-toggle-button").click();

  await selector.selectOption("view:boot-doms");
  await expect(page.locator("#enclosure-panel-title")).toContainText("Demo Boot Modules");
  await page.locator('#slot-grid .slot-tile[data-slot="0"]').click();
  await expect(page.locator("#detail-kv-grid")).toContainText(multi ? "SuperMicro SSD" : "Demo Boot Flash 128GB");
  await expect(page.locator("#detail-kv-grid")).toContainText("34 C");
  await selector.selectOption("view:nvme-carrier-x4");
  await expect(page.locator("#enclosure-panel-title")).toContainText("Demo 4x NVMe Carrier");
  await page.locator('#slot-grid .slot-tile[data-slot="0"]').click();
  if (multi) {
    const widths = [];
    for (const [slot, size] of ["2280", "22110", "22110", "2280"].entries()) {
      const tile = page.locator(`#slot-grid .slot-tile[data-slot="${slot}"]`);
      await expect(tile).toHaveAttribute("data-slot-size", size);
      await expect(tile).toContainText(`Form Factor: ${size}`);
      widths.push((await tile.boundingBox()).width);
    }
    expect(widths[1]).toBeGreaterThan(widths[0]);
    expect(widths[1]).toBeCloseTo(widths[2]);
    expect(widths[0]).toBeCloseTo(widths[3]);
    const detail = page.locator("#detail-kv-grid");
    await expect(detail).toContainText("Samsung SSD 970 EVO 2TB");
    // Slot 0 is already selected; clicking it again closes its details.
    for (const [slot, role, vdev] of [[1, "log", "mirror-9"], [2, "log", "mirror-9"],
                                      [3, "cache", "cache"], [0, "cache", "cache"]]) {
      await page.locator(`#slot-grid .slot-tile[data-slot="${slot}"]`).click();
      for (const [field, value] of [["Class", role], ["Vdev", vdev], ["Pool", "demo-capacity"]]) {
        const row = detail.locator(".kv-row").filter({ has: page.getByText(field, { exact: true }) });
        await expect(row.locator(".kv-value")).toHaveText(value);
      }
    }
  } else {
    await expect(page.locator("#detail-kv-grid")).toContainText("Demo NVMe Flash 2TB");
  }
  await expect(page.locator("#detail-kv-grid")).toContainText("DEMO-SN-NVME-0000");
  await page.locator("#heatmap-toggle-button").click();
  await expect(page.locator('#slot-grid .slot-tile[data-slot="0"] .slot-heatmap-value')).toBeVisible();

  await expect(page.locator("#refresh-button")).toBeDisabled();
  await expect(page.locator("#disk-inventory-sync-controls")).toHaveClass(/hidden/);
  await expect(page.locator("#mapping-panel")).toBeHidden();
  await expect(page.locator("#export-mappings-button")).toBeHidden();
  await expect(page.locator("#import-mappings-button")).toBeHidden();
  await expect(page.locator("#sas-fabric-refresh-button")).toBeHidden();
  if (multi) {
    const systems = page.locator("#system-select");
    await expect(systems).toBeEnabled();
    for (const [id, shelf, serial] of [["demo-scale", "Demo SCALE front", "DEMO-SN-SCALE-FRONT-0000"],
                                        ["demo-ha", "Demo shared shelf - head A", "DEMO-SN-HA-SHARED-0000"]]) {
      await systems.selectOption(id);
      await expect(page.locator("#enclosure-panel-title")).toContainText(shelf);
      await page.locator('#slot-grid .slot-tile[data-slot="0"]').click();
      await expect(page.locator("#detail-kv-grid")).toContainText(serial);
      await page.locator("#history-toggle-button").click();
      await expect(page.locator("#history-metric-grid")).toContainText("Temperature");
      await expect(selector.locator('option[value="view:nvme-carrier-x4"]')).toHaveCount(0);
    }
    await page.goBack();
    await expect(systems).toHaveValue("demo-scale");
    await systems.selectOption("demo-system");
    await expect(selector.locator('option[value="view:nvme-carrier-x4"]')).toHaveCount(1);
  } else {
    await expect(page.locator("#system-select")).toBeHidden();
    await expect(page.locator("#system-select-static")).toHaveText("Demo Storage Host");
  }
  expect(await visibleDisabledControls(page)).toEqual([]);
  expect(consoleErrors).toEqual([]);
  expect(outboundRequests).toEqual([]);
});

test("public demo works from a Pages subpath through reload and history navigation", async ({ page }) => {
  const fixture = await startPagesServer(resolvePublicDemoArtifact());
  const failedResponses = [];
  expect(isExpectedPagesRequest("/truenas-jbod-ui/?review=1")).toBe(true);
  expect(isExpectedPagesRequest(CHROME_LOCALHOST_DEVTOOLS_PROBE)).toBe(true);
  expect(isExpectedPagesRequest("/outside-pages-subpath")).toBe(false);
  page.on("response", (response) => {
    if (response.status() >= 400) {
      failedResponses.push(`${response.status()} ${response.url()}`);
    }
  });
  try {
    await page.goto(fixture.baseURL, { waitUntil: "load" });
    await expect(page.locator(".snapshot-banner-badge")).toContainText("Demo data");
    const probeResponse = await page.request.get(
      new URL(CHROME_LOCALHOST_DEVTOOLS_PROBE, fixture.baseURL).href,
    );
    expect(probeResponse.status()).toBe(404);
    await page.reload({ waitUntil: "load" });
    await page.goto(`${fixture.baseURL}?review=1`, { waitUntil: "load" });
    await expect(page.locator("#enclosure-panel-title")).toContainText("Demo 60-Bay Top Loader");
    expect(new URL(page.url()).searchParams.get("review")).toBe("1");
    await page.goBack({ waitUntil: "load" });
    await expect(page.locator("#enclosure-panel-title")).toContainText("Demo 60-Bay Top Loader");
    expect(new URL(page.url()).searchParams.has("review")).toBe(false);
    await page.goForward({ waitUntil: "load" });
    await expect(page.locator("#enclosure-panel-title")).toContainText("Demo 60-Bay Top Loader");
    expect(new URL(page.url()).searchParams.get("review")).toBe("1");
  } finally {
    await fixture.close();
  }
  expect(failedResponses).toEqual([]);
  expect(fixture.requests.length).toBeGreaterThanOrEqual(3);
  expect(fixture.requests.map((requestURL) => new URL(requestURL, fixture.baseURL).pathname))
    .toContain(CHROME_LOCALHOST_DEVTOOLS_PROBE);
  const unexpectedPagesRequests = fixture.requests.filter(
    (requestURL) => !isExpectedPagesRequest(requestURL),
  );
  expect(unexpectedPagesRequests).toEqual([]);
});

test("public demo desktop accessibility contract holds at supported viewports", async ({ page }) => {
  const demoURL = pathToFileURL(resolvePublicDemoArtifact()).href;
  const consoleErrors = [];
  page.on("console", (message) => {
    if (message.type() === "error") {
      consoleErrors.push(message.text());
    }
  });
  for (const viewport of [
    { width: 1280, height: 720 },
    { width: 1920, height: 1080 },
  ]) {
    await page.setViewportSize(viewport);
    await page.goto(demoURL, { waitUntil: "load" });
    await expect(page.locator("main")).toHaveCount(1);
    await expect(page.getByRole("heading", { level: 1 })).toHaveCount(1);
    await expect(page.locator("#enclosure-select")).toHaveAccessibleName(/enclosure|view/i);
    // Older saved demos show the hint only on small screens (#2011).
    await expect.poll(() => page.evaluate((followsOverflow) => {
      const shell = document.getElementById("chassis-shell");
      const shown = getComputedStyle(document.getElementById("slot-scroll-hint")).display !== "none";
      return shown === (followsOverflow && shell.scrollWidth > shell.clientWidth + 1);
    }, scrollHintFollowsOverflow)).toBe(true);
    const geometry = await page.evaluate(() => ({
      clientWidth: document.documentElement.clientWidth,
      scrollWidth: document.documentElement.scrollWidth,
      rightmost: Math.max(
        ...Array.from(document.querySelectorAll("button, select"))
          .filter((element) => {
            const style = getComputedStyle(element);
            return style.visibility !== "hidden" && style.display !== "none" && !element.closest("#slot-grid");
          })
          .map((element) => element.getBoundingClientRect().right),
      ),
      unnamedButtons: Array.from(document.querySelectorAll("button"))
        .filter((button) => {
          const style = getComputedStyle(button);
          return style.visibility !== "hidden" && style.display !== "none";
        })
        .filter((button) => !(button.getAttribute("aria-label") || button.textContent || "").trim())
        .length,
    }));
    expect(geometry.scrollWidth).toBeLessThanOrEqual(geometry.clientWidth + 1);
    expect(geometry.rightmost).toBeLessThanOrEqual(geometry.clientWidth + 1);
    expect(geometry.unnamedButtons).toBe(0);
    if (viewport.width === 1920) {
      const systemCardWidth = await page.locator(".system-select-card").evaluate(
        (element) => element.getBoundingClientRect().width,
      );
      const enclosureCardWidth = await page.locator(".enclosure-select-card").evaluate(
        (element) => element.getBoundingClientRect().width,
      );
      expect(systemCardWidth).toBeGreaterThanOrEqual(224);
      expect(enclosureCardWidth).toBeGreaterThanOrEqual(384);
    }
  }

  await page.emulateMedia({ reducedMotion: "reduce" });
  expect(await page.evaluate(() => matchMedia("(prefers-reduced-motion: reduce)").matches)).toBe(true);
  const firstSlot = page.locator("#slot-grid .slot-tile").first();
  await firstSlot.focus();
  await expect(firstSlot).toBeFocused();
  await page.keyboard.press("Shift+Tab");
  await page.keyboard.press("Tab");
  await expect(firstSlot).toBeFocused();
  const focusStyle = await firstSlot.evaluate((element) => {
    const style = getComputedStyle(element);
    return { outlineStyle: style.outlineStyle, outlineWidth: parseFloat(style.outlineWidth) };
  });
  expect(focusStyle.outlineStyle).not.toBe("none");
  expect(focusStyle.outlineWidth).toBeGreaterThanOrEqual(2);

  const contrast = await page.evaluate(() => {
    const rgba = (value) => {
      const match = value.match(/rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)/);
      return match ? [Number(match[1]), Number(match[2]), Number(match[3]), Number(match[4] ?? 1)] : null;
    };
    const luminance = (color) => {
      const channels = color.slice(0, 3).map((value) => {
        const normalized = value / 255;
        return normalized <= 0.03928 ? normalized / 12.92 : ((normalized + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
    };
    const background = (element) => {
      const base = getComputedStyle(document.documentElement).getPropertyValue("--bg").trim();
      const baseMatch = base.match(/^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i);
      let result = baseMatch
        ? [parseInt(baseMatch[1], 16), parseInt(baseMatch[2], 16), parseInt(baseMatch[3], 16)]
        : [12, 16, 21];
      const ancestors = [];
      for (let current = element; current; current = current.parentElement) {
        ancestors.push(current);
      }
      for (const current of ancestors.reverse()) {
        const color = rgba(getComputedStyle(current).backgroundColor);
        if (!color || color[3] <= 0) {
          continue;
        }
        result = color.slice(0, 3).map((channel, index) => (
          channel * color[3] + result[index] * (1 - color[3])
        ));
      }
      return [...result, 1];
    };
    const result = {};
    for (const selector of ["#status-text", ".snapshot-banner-badge", ".summary-note", "#enclosure-select"]) {
      const element = document.querySelector(selector);
      const foreground = element ? rgba(getComputedStyle(element).color) : null;
      const behind = element ? background(element) : null;
      if (!foreground || !behind) {
        result[selector] = 0;
        continue;
      }
      const light = Math.max(luminance(foreground), luminance(behind));
      const dark = Math.min(luminance(foreground), luminance(behind));
      result[selector] = (light + 0.05) / (dark + 0.05);
    }
    return result;
  });
  for (const [selector, ratio] of Object.entries(contrast)) {
    expect(ratio, `${selector} text contrast`).toBeGreaterThanOrEqual(4.5);
  }

  // A 640 CSS-pixel viewport is the layout width of a supported 1280-pixel desktop window at 200% browser zoom.
  await page.setViewportSize({ width: 640, height: 720 });
  await page.goto(demoURL, { waitUntil: "load" });
  const zoomGeometry = await page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
  }));
  expect(zoomGeometry.scrollWidth).toBeLessThanOrEqual(zoomGeometry.clientWidth + 1);
  expect(consoleErrors).toEqual([]);
});

if (process.env.PUBLIC_DEMO_URL) {
  test("published public demo loads anonymously with exact provenance and same-origin requests", async ({ page }) => {
    const publishedURL = process.env.PUBLIC_DEMO_URL;
    const unexpected = [];
    const failed = [];
    const expectedOrigin = new URL(publishedURL).origin;
    page.on("request", (request) => {
      const target = new URL(request.url());
      if (!/^(?:data|blob):/.test(target.protocol) && target.origin !== expectedOrigin) {
        unexpected.push(request.url());
      }
    });
    page.on("response", (response) => {
      if (response.status() >= 400) {
        failed.push(`${response.status()} ${response.url()}`);
      }
    });
    await page.goto(publishedURL, { waitUntil: "load" });
    await expect(page.locator(".snapshot-banner-badge")).toContainText("Demo data");
    await expect(page.locator(".snapshot-banner-about")).toContainText("Source revision");
    await expect(page.locator(".snapshot-banner-about")).toContainText("Build ID");
    await page.reload({ waitUntil: "load" });
    await expect(page.locator("#slot-grid .slot-tile")).toHaveCount(60);
    expect(unexpected).toEqual([]);
    expect(failed).toEqual([]);
  });
}

test("current-source heat-map overlays win the face and empty-bay cascade", async ({ page }) => {
  const artifactPath = resolveSlotFocusArtifact();
  const consoleErrors = [];
  const pageErrors = [];
  page.on("console", (message) => {
    if (message.type() === "error") {
      consoleErrors.push(message.text());
    }
  });
  page.on("pageerror", (error) => pageErrors.push(error.message));
  await page.goto(pathToFileURL(artifactPath).href, { waitUntil: "load" });

  const computedOverlays = await page.locator("#slot-grid .slot-tile").first().evaluate((tile) => {
    const shell = document.getElementById("chassis-shell");
    const results = {};
    const faces = [
      { name: "generic", faceStyle: "generic", layoutMode: "standard-3.5" },
      { name: "top-loader", faceStyle: "top-loader", layoutMode: "top-loader-3.5" },
      { name: "unifi-drive", faceStyle: "unifi-drive", layoutMode: "unifi-1row" },
    ];
    for (const face of faces) {
      shell.dataset.faceStyle = face.faceStyle;
      shell.dataset.layoutMode = face.layoutMode;
      for (const stateName of ["state-healthy", "state-empty"]) {
        tile.className = `slot-tile ${stateName} heatmap-active`;
        tile.style.setProperty("--heatmap-rgb", "17, 34, 51");
        tile.style.setProperty("--heatmap-alpha", "0.62");
        const activeStyle = getComputedStyle(tile, "::before");
        results[`${face.name}:${stateName}:active`] = {
          content: activeStyle.content,
          backgroundImage: activeStyle.backgroundImage,
        };

        tile.className = `slot-tile ${stateName} heatmap-missing`;
        const missingStyle = getComputedStyle(tile, "::before");
        results[`${face.name}:${stateName}:missing`] = {
          content: missingStyle.content,
          backgroundImage: missingStyle.backgroundImage,
        };
      }
    }
    return results;
  });

  const activeFailures = Object.entries(computedOverlays)
    .filter(([key, style]) => key.endsWith(":active") && (
      style.content === "none" || !style.backgroundImage.includes("17, 34, 51")
    ))
    .map(([key]) => key);
  const missingFailures = Object.entries(computedOverlays)
    .filter(([key, style]) => key.endsWith(":missing") && (
      style.content === "none" || !style.backgroundImage.includes("repeating-linear-gradient(135deg")
    ))
    .map(([key]) => key);
  expect.soft(activeFailures, "every face/state must retain active heat-map paint").toEqual([]);
  expect.soft(missingFailures, "every face/state must retain the missing-data hatch").toEqual([]);
  expect(consoleErrors).toEqual([]);
  expect(pageErrors).toEqual([]);
});

test("enclosure selector keeps its quoted option, focus, and node across a normal render", async ({ page }) => {
  const artifactPath = resolveSlotFocusArtifact();
  const consoleErrors = [];
  const pageErrors = [];
  page.on("console", (message) => {
    if (message.type() === "error") {
      consoleErrors.push(message.text());
    }
  });
  page.on("pageerror", (error) => pageErrors.push(error.message));
  await page.goto(pathToFileURL(artifactPath).href, { waitUntil: "load" });

  const observation = await page.evaluate(async () => {
    const select = document.getElementById("enclosure-select");
    const selectedValue = "enclosure:synthetic-enclosure";
    const originalOption = Array.from(select.options).find((option) => option.value === selectedValue);
    if (!originalOption) {
      throw new Error("synthetic enclosure option is missing");
    }
    const mutations = [];
    const observer = new MutationObserver((records) => mutations.push(...records));
    observer.observe(select, { childList: true, subtree: true });
    select.focus();
    document.getElementById("sas-fabric-toggle-button").click();
    await new Promise((resolve) => queueMicrotask(resolve));
    observer.disconnect();
    return {
      childMutations: mutations.filter((record) => record.type === "childList").length,
      focused: document.activeElement === select,
      sameOption: originalOption === Array.from(select.options).find((option) => option.value === selectedValue)
        && originalOption.isConnected,
      selected: originalOption.selected,
      value: select.value,
      text: originalOption.text,
    };
  });

  expect(observation).toEqual({
    childMutations: 0,
    focused: true,
    sameOption: true,
    selected: true,
    value: "enclosure:synthetic-enclosure",
    text: 'Saved copy · Synthetic "Enclosure"',
  });
  expect(consoleErrors).toEqual([]);
  expect(pageErrors).toEqual([]);
});

test("slot keyboard selection preserves the focused tile DOM identity", async ({ page }) => {
  const demoPath = resolveSlotFocusArtifact();
  await page.goto(pathToFileURL(demoPath).href, { waitUntil: "load" });

  const tile = page.locator("#slot-grid .slot-tile:not(.filtered-out)").first();
  await expect(tile).toBeVisible();
  const originalTile = await tile.elementHandle();
  expect(originalTile).toBeTruthy();

  await tile.focus();
  await page.keyboard.press("Enter");

  await expect(tile).toHaveClass(/selected/);
  await expect(tile).toHaveAttribute("aria-pressed", "true");
  expect(await originalTile.evaluate((node) => node.isConnected && document.activeElement === node)).toBeTruthy();

  await page.keyboard.press("Space");
  await expect(tile).not.toHaveClass(/selected/);
  await expect(tile).toHaveAttribute("aria-pressed", "false");
  expect(await originalTile.evaluate((node) => node.isConnected && document.activeElement === node)).toBeTruthy();
});

test("slot grid arrow navigation moves visible focus", async ({ page }) => {
  const demoPath = resolveSlotFocusArtifact();
  await page.goto(pathToFileURL(demoPath).href, { waitUntil: "load" });

  const tiles = page.locator("#slot-grid .slot-tile:not(.filtered-out)");
  expect(await tiles.count()).toBeGreaterThan(1);
  const firstSlot = await tiles.first().getAttribute("data-slot");
  await tiles.first().focus();

  const focusStyle = await tiles.first().evaluate((node) => {
    const style = getComputedStyle(node);
    return { outlineStyle: style.outlineStyle, outlineWidth: style.outlineWidth };
  });
  expect(focusStyle.outlineStyle).not.toBe("none");
  expect(Number.parseFloat(focusStyle.outlineWidth)).toBeGreaterThan(0);

  await page.keyboard.press("ArrowRight");
  const activeSlot = await page.evaluate(() => document.activeElement?.dataset?.slot || null);
  expect(activeSlot).not.toBe(firstSlot);
  expect(activeSlot).toBeTruthy();

  await page.keyboard.press("Tab");
  const tabSlot = await page.evaluate(() => document.activeElement?.dataset?.slot || null);
  expect(tabSlot).toBeTruthy();
  expect(tabSlot).not.toBe(activeSlot);
});

test("delegated slot hover preserves identify state and tooltip behavior", async ({ page }) => {
  const demoPath = resolveSlotFocusArtifact();
  await page.goto(pathToFileURL(demoPath).href, { waitUntil: "load" });

  const identifyTile = page.locator("#slot-grid .slot-tile.state-identify:not(.filtered-out)").first();
  await expect(identifyTile).toBeVisible();
  await identifyTile.hover();

  await expect(identifyTile).toHaveClass(/state-identify/);
  await expect(page.locator("#slot-tooltip")).toHaveAttribute("aria-hidden", "false");

  await page.mouse.move(0, 0);
  await expect(page.locator("#slot-tooltip")).toHaveAttribute("aria-hidden", "true");
});

test("slot grid rebuild restores focus to the same visible slot", async ({ page }) => {
  const demoPath = resolveSlotFocusArtifact();
  const pageErrors = [];
  page.on("pageerror", (error) => pageErrors.push(error.message));
  await page.goto(pathToFileURL(demoPath).href, { waitUntil: "load" });

  const tile = page.locator("#slot-grid .slot-tile:not(.filtered-out)").first();
  await expect(tile).toBeVisible();
  const slotNumber = await tile.getAttribute("data-slot");
  await tile.focus();

  const focusTransition = await page.evaluate(() => {
    const search = document.getElementById("search-box");
    const before = document.activeElement?.dataset?.slot || null;
    search.value = "";
    search.dispatchEvent(new Event("input", { bubbles: true }));
    return {
      before,
      after: document.activeElement?.dataset?.slot || null,
      activeTag: document.activeElement?.tagName || null,
    };
  });

  expect(pageErrors).toEqual([]);
  expect(focusTransition).toEqual({ before: slotNumber, after: slotNumber, activeTag: "BUTTON" });
  await expect(page.locator(`#slot-grid .slot-tile[data-slot="${slotNumber}"]`)).toBeVisible();
});
