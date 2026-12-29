"use strict";

const { test, expect } = require("@playwright/test");
const { spawnSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const repoRoot = path.resolve(__dirname, "..");
const appSource = fs.readFileSync(path.join(repoRoot, "app/static/app.js"), "utf8");
const inventoryAgeSource = fs.readFileSync(path.join(repoRoot, "app/static/app_inventory_age.js"), "utf8");
const smartFormattersSource = fs.readFileSync(path.join(repoRoot, "app/static/app_smart_formatters.js"), "utf8");
const storageViewTilesSource = fs.readFileSync(path.join(repoRoot, "app/static/app_storage_view_tiles.js"), "utf8");
const historyViewHelpersSource = fs.readFileSync(path.join(repoRoot, "app/static/app_history_view_helpers.js"), "utf8");
const styleSource = fs.readFileSync(path.join(repoRoot, "app/static/style.css"), "utf8");
const syntheticRuntime = {
  system_id: "synthetic-system",
  system_label: "Synthetic System",
  views: [
    {
      id: "saved-chassis",
      label: "Saved Chassis",
      kind: "ses_enclosure",
      template_id: "synthetic-profile",
      profile_id: "synthetic-profile",
      profile_label: "Synthetic Profile",
      face_style: "generic",
      latch_edge: "bottom",
      bay_size: "3.5",
      enabled: true,
      render: { show_in_main_ui: true },
      binding: { mode: "auto" },
      order: 10,
      template_label: "Synthetic Profile",
      slot_layout: [[0]],
      source: "selected_enclosure_snapshot",
      backing_enclosure_id: "enc-a",
      backing_enclosure_label: "Live Shelf",
      notes: ["Synthetic saved chassis view."],
      matched_count: 1,
      slot_count: 1,
      slots: [
        {
          slot_index: 0,
          slot_label: "00",
          occupied: true,
          state: "matched",
          source: "snapshot_slot",
          snapshot_slot: 0,
          device_name: "sdx",
          serial: "LIVE-SERIAL-0",
          gptid: "synthetic-gptid-0",
          description: "Synthetic saved slot",
        },
      ],
    },
  ],
};

function buildCurrentSourceFixture() {
  const tempDir = fs.mkdtempSync(path.join(os.tmpdir(), "jbod-saved-view-selection-"));
  const outputPath = path.join(tempDir, "index.html");
  const runtimePath = path.join(tempDir, "storage-view-runtime.json");
  const malformedConfigPath = path.join(tempDir, "malformed-config.yaml");
  fs.writeFileSync(runtimePath, JSON.stringify(syntheticRuntime), "utf8");
  fs.writeFileSync(malformedConfigPath, "systems: [\n", "utf8");
  const python = process.env.PYTHON || (process.platform === "win32" ? "python" : "python3");
  const generatorPath = path.join(repoRoot, "scripts/build_current_source_browser_fixture.py");
  const result = spawnSync(
    python,
    [generatorPath, "--output", outputPath, "--live-mode-runtime", runtimePath],
    {
      cwd: repoRoot,
      encoding: "utf8",
      env: { ...process.env, APP_CONFIG_PATH: malformedConfigPath },
    }
  );
  if (result.status !== 0) {
    const error = new Error(`Current-source fixture generation failed:\n${result.stdout}\n${result.stderr}`);
    fs.rmSync(tempDir, { recursive: true, force: true });
    throw error;
  }
  return { tempDir, html: fs.readFileSync(outputPath, "utf8") };
}

syntheticRuntime.views.push({...syntheticRuntime.views[0], id:"saved-second", label:"Second Chassis"});

let fixture;

test.beforeAll(() => {
  fixture = buildCurrentSourceFixture();
});

test.afterAll(() => {
  if (fixture?.tempDir) fs.rmSync(fixture.tempDir, { recursive: true, force: true });
});

test.use({ viewport: { width: 1280, height: 900 } });
async function openFixture(page) {
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.route("https://synthetic.invalid/**", async route => {
    const url = new URL(route.request().url());
    if (url.pathname === "/") return route.fulfill({contentType:"text/html",body:fixture.html.replace('historyConfigured: false', 'historyConfigured: true')});
    if (url.pathname === "/static/app_requests.js") return route.fulfill({ path: path.join(repoRoot, "app/static/app_requests.js") });
    if (url.pathname === "/static/app_inventory_age.js") return route.fulfill({contentType:"text/javascript",body:inventoryAgeSource});
    if (url.pathname === "/static/app_smart_formatters.js") return route.fulfill({contentType:"text/javascript",body:smartFormattersSource});
    if (url.pathname === "/static/app_storage_view_tiles.js") return route.fulfill({contentType:"text/javascript",body:storageViewTilesSource});
    if (url.pathname === "/static/app_history_view_helpers.js") return route.fulfill({contentType:"text/javascript",body:historyViewHelpersSource});
    if (url.pathname === "/static/app.js") return route.fulfill({contentType:"text/javascript",body:appSource});
    if (url.pathname === "/static/style.css") return route.fulfill({contentType:"text/css",body:styleSource});
    let payload = {ok:true,available:false};
    if(url.pathname === "/api/storage-views") payload=syntheticRuntime;
    if(url.pathname === "/api/history/status") payload={configured:true,available:true};
    if((url.pathname.includes("/api/history/") || url.pathname.endsWith("/history")) && !url.pathname.endsWith("status")) payload={available:true,samples:[],events:[],summary:{}};
    if(url.pathname.includes("estimate")) payload={selected_allowed:true,html_size_label:"1 KiB",zip_size_label:"1 KiB",selected_within_limit:true};
    return route.fulfill({contentType:"application/json",body:JSON.stringify(payload)});
  });
  await page.goto("https://synthetic.invalid/");
  return errors;
}
test("export scope keyboard focus survives estimates and native close returns focus", async ({page}) => {
  const errors=await openFixture(page);
  const opener=page.locator("#export-snapshot-button");
  await opener.click();
  await expect(page.getByRole("dialog",{name:"Save an offline copy"})).toBeVisible();
  await page.locator("#export-include-views-toggle").check();
  const check=page.locator("[data-export-storage-view-id]").nth(1);
  await check.focus();
  await check.evaluate(node=>window.__originalExportCheckbox=node);
  await page.keyboard.press("Space");
  await expect.poll(()=>page.evaluate(()=>document.activeElement===window.__originalExportCheckbox && window.__originalExportCheckbox.isConnected)).toBe(true);
  await page.keyboard.press("Tab");
  await page.keyboard.press("Shift+Tab");
  await expect(check).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(opener).toBeFocused();
  await opener.press("Enter");
  await page.locator("#export-snapshot-cancel").click();
  await expect(opener).toBeFocused();
  expect(errors).toEqual([]);
});
for (const kind of ["enclosure", "view"]) {
  test(`last optional ${kind} export checkbox retains keyboard focus through estimate`, async ({page}) => {
    if (kind === "enclosure") await page.addInitScript(() => {
      Object.defineProperty(window, "APP_BOOTSTRAP", { configurable: true, set(value) {
        value.snapshot.enclosures.push({...value.snapshot.enclosures[0], id: "enc-b", label: "Second Shelf"});
        Object.defineProperty(window, "APP_BOOTSTRAP", {value, writable: true, configurable: true});
      }});
    });
    const errors = await openFixture(page);
    const enclosure = kind === "enclosure";
    const toggle = page.locator(enclosure ? "#export-include-enclosures-toggle" : "#export-include-views-toggle");
    const boxes = page.locator(enclosure ? "[data-export-enclosure-id]" : "[data-export-storage-view-id]");
    const inclusionKey = enclosure ? "include_live_enclosures" : "include_storage_views";
    const idsKey = enclosure ? "enclosure_ids" : "storage_view_ids";
    await page.locator("#export-snapshot-button").click();
    await toggle.check();
    if (!enclosure) await boxes.nth(1).uncheck();
    const target = boxes.nth(enclosure ? 1 : 0);
    await target.focus();
    await expect(target).toBeChecked();
    await target.evaluate(node => window.__lastExportCheckbox = node);
    let pending;
    await page.route("**/api/export/enclosure-snapshot/estimate?**", route => { pending = route; });
    await page.keyboard.press("Space");
    await expect.poll(() => Boolean(pending)).toBe(true);
    expect(pending.request().postDataJSON()[inclusionKey]).toBe(false);
    expect(pending.request().postDataJSON()[idsKey]).toEqual([]);
    await expect(toggle).not.toBeChecked();
    await expect(target).not.toBeChecked();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    const focusState = () => page.evaluate(() => ({
      connected: window.__lastExportCheckbox.isConnected,
      focused: document.activeElement === window.__lastExportCheckbox,
      visible: window.__lastExportCheckbox.getClientRects().length > 0,
      active: document.activeElement.tagName,
    }));
    expect(await focusState()).toEqual({connected: true, focused: true, visible: true, active: "INPUT"});
    await pending.fulfill({contentType: "application/json", body: JSON.stringify({
      selected_allowed: true, html_size_label: "2 KiB", zip_size_label: "2 KiB", selected_within_limit: true,
    })});
    await expect(page.locator("#export-snapshot-estimate")).toContainText("2 KiB");
    expect(await focusState()).toEqual({connected: true, focused: true, visible: true, active: "INPUT"});
    expect(await target.evaluate(node => node === window.__lastExportCheckbox)).toBe(true);
    if (enclosure) {
      await expect(boxes.nth(0)).toBeChecked();
      await expect(boxes.nth(0)).toBeDisabled();
    }
    // Space must reselect the same still-focused input and restore payload inclusion.
    pending = null;
    await page.keyboard.press("Space");
    await expect.poll(() => Boolean(pending)).toBe(true);
    expect(pending.request().postDataJSON()[inclusionKey]).toBe(true);
    expect(pending.request().postDataJSON()[idsKey].sort()).toEqual(enclosure ? ["enc-a", "enc-b"] : ["saved-chassis"]);
    await pending.fulfill({contentType: "application/json", body: JSON.stringify({
      selected_allowed: true, html_size_label: "3 KiB", zip_size_label: "3 KiB", selected_within_limit: true,
    })});
    await expect(page.locator("#export-snapshot-estimate")).toContainText("3 KiB");
    await expect(target).toBeChecked();
    await expect(target).toBeFocused();
    await page.keyboard.press("Tab");
    await page.keyboard.press("Shift+Tab");
    await expect(target).toBeFocused();
    // Explicit top-level opt-out still collapses the scope list.
    await toggle.uncheck();
    await expect(target).toBeHidden();
    await page.keyboard.press("Escape");
    await expect(page.locator("#export-snapshot-button")).toBeFocused();
    expect(errors).toEqual([]);
  });
}

test("history exposes mode/expanded state and returns focus on internal close", async ({page}) => {
  const errors=await openFixture(page);
  const opener=page.locator("#history-toggle-button");
  await expect(opener).toBeVisible();
  await expect(opener).toHaveAttribute("aria-expanded","false");
  await opener.click();
  await expect(opener).toHaveAttribute("aria-expanded","true");
  const total=page.locator('[data-history-io-mode="total"]');
  const rate=page.locator('[data-history-io-mode="average"]');
  await expect(total).toHaveAttribute("aria-pressed","true");
  await rate.click();
  await expect(rate).toHaveAttribute("aria-pressed","true");
  await expect(total).toHaveAttribute("aria-pressed","false");
  await page.locator("#history-close-button").click();
  await expect(opener).toBeFocused();
  await expect(opener).toHaveAttribute("aria-expanded","false");
  expect(errors).toEqual([]);
});

for (const kind of ["enclosure", "system"]) {
 test(`uncached ${kind} transition keeps previous inventory non-actionable through failure and recovery`, async ({page}) => {
  await page.addInitScript(() => {
    Object.defineProperty(window, "APP_BOOTSTRAP", { configurable:true, set(value) {
      value.snapshot.systems.push({...value.snapshot.systems[0],id:"synthetic-second",label:"Second System"});
      value.snapshot.enclosures.push({...value.snapshot.enclosures[0],id:"enc-b",label:"Second Shelf"});
      Object.defineProperty(window,"APP_BOOTSTRAP",{value,writable:true,configurable:true});
    }});
  });
  const errors=await openFixture(page);
  let pending;
  let writes=0;
  page.on("request", req=>{if(req.method()!=="GET" && /mapping|led/.test(req.url())) writes++;});
  await page.route("**/api/inventory?**", route=>{pending=route;});
  const selector=page.locator(kind==="system"?"#system-select":"#enclosure-select");
  await selector.selectOption(kind==="system"?"synthetic-second":"enclosure:enc-b");
  await expect.poll(()=>Boolean(pending)).toBe(true);
  await expect(page.locator("#inventory-scope-note")).toContainText("Still showing the previous enclosure");
  expect(await page.locator("#slot-grid").evaluate(n=>n.inert)).toBe(true);
  await page.locator('#slot-grid [data-slot="0"]').dispatchEvent("click");
  await expect(page.locator("#detail-content")).toBeHidden();
  expect(writes).toBe(0);
  await pending.fulfill({contentType:"application/json",body:JSON.stringify({ok:false,detail:"Synthetic inventory unavailable"})});
  await expect(page.locator("#status-text")).toContainText("Refresh failed");
  expect(await page.locator("#slot-grid").evaluate(n=>n.inert)).toBe(true);
  const replacement=await page.evaluate(()=>JSON.parse(JSON.stringify(window.APP_BOOTSTRAP.snapshot)));
  replacement.selected_system_id=kind==="system"?"synthetic-second":"synthetic-system";
  replacement.selected_enclosure_id="enc-b";
  replacement.selected_enclosure_label="Second Shelf";
  replacement.slots[0].serial="SYNTHETIC-SECOND";
  replacement.slots[0].enclosure_id="enc-b";
  pending=null;
  await page.locator("#refresh-button").click();
  await expect.poll(()=>Boolean(pending)).toBe(true);
  await pending.fulfill({contentType:"application/json",body:JSON.stringify(replacement)});
  await expect(page.locator("#inventory-scope-note")).toBeHidden();
  expect(await page.locator("#slot-grid").evaluate(n=>n.inert)).toBe(false);
  await page.locator('#slot-grid [data-slot="0"]').click();
  await expect(page.locator("#detail-kv-grid")).toContainText("SYNTHETIC-SECOND");
  expect(writes).toBe(0);
  await expect(page.locator("#export-snapshot-button")).toBeEnabled();
  expect(errors).toEqual([]);
 });
}

test("failed history query is neutral and has a working retry", async ({page}) => {
 const errors=await openFixture(page);
 let fail=true;
 await page.route("**/api/slots/*/history?**", route=>route.fulfill({contentType:"application/json",body:JSON.stringify(fail?{ok:false,detail:"Synthetic query unavailable"}:{available:true,metrics:{},events:[],summary:{}})}));
 await page.locator("#history-toggle-button").click();
 await expect(page.locator("#detail-history-summary")).toContainText("History query failed");
 await expect(page.locator("#detail-history-summary")).not.toContainText("backend reachable");
 fail=false;
 await page.getByRole("button",{name:"Retry History",exact:true}).click();
 await expect(page.locator("#detail-history-error")).toBeHidden();
 expect(errors).toEqual([]);
});

test("selected saved-view export explains included and omitted slot identity", async ({page}) => {
 const errors=await openFixture(page);
 await page.locator("#enclosure-select").selectOption("view:saved-second");
 await page.locator('#slot-grid [data-slot="0"]').click();
 await page.locator("#export-snapshot-button").click();
 await expect(page.locator("#export-snapshot-note")).toContainText("Second Chassis is not included");
 await page.locator("#export-include-views-toggle").check();
 await expect(page.locator("#export-snapshot-note")).toContainText("Second Chassis slot 00 will stay selected");
 await page.keyboard.press("Escape");
 expect(errors).toEqual([]);
});
test("quiet storage-view failure exposes stale options and a working retry", async ({page}) => {
 const errors=await openFixture(page);
 const snapshot=await page.evaluate(()=>window.APP_BOOTSTRAP.snapshot);
 await page.route("**/api/inventory?**", route=>route.fulfill({contentType:"application/json",body:JSON.stringify(snapshot)}));
 let fail=true;
 await page.route("**/api/storage-views?**", route=>route.fulfill({contentType:"application/json",body:JSON.stringify(fail?{ok:false,detail:"Synthetic runtime unavailable"}:syntheticRuntime)}));
 await page.locator("#refresh-button").click();
 await expect(page.locator("#storage-view-runtime-note")).toContainText("Previous views are not actionable");
 await expect(page.locator('#enclosure-select option[value="view:saved-second"]')).toBeDisabled();
 fail=false;
 await page.getByRole("button",{name:"Retry storage views",exact:true}).click();
 await expect(page.locator("#storage-view-runtime-note")).toHaveText("");
 await expect(page.locator('#enclosure-select option[value="view:saved-second"]')).toBeEnabled();
 expect(errors).toEqual([]);
});

for (const phase of ["read", "preview"]) {
 test(`abandoned ${phase} import clears real input and permits same-file retry`, async ({page}) => {
  await page.addInitScript(() => {
   Object.defineProperty(window,"APP_BOOTSTRAP",{configurable:true,set(value){
    value.writePolicy={enabled:true,mode:"network",reason:"Synthetic fixture write policy"};
    Object.defineProperty(window,"APP_BOOTSTRAP",{value,writable:true,configurable:true});
   }});
  });
  const errors=await openFixture(page);
  const served=await page.evaluate(async()=>await (await fetch("/static/app.js")).text());
  expect(served).toBe(appSource);
  const requests=[]; let preview;
  await page.route("**/api/mappings/import**",route=>{
   requests.push(route.request().url());
   if(route.request().url().includes("/preview")) {preview=route;return;}
   return route.fulfill({contentType:"application/json",body:JSON.stringify({ok:false,detail:"No synthetic import authorized"})});
  });
  await page.evaluate(phase=>{
   window.__importChanges=0;
   document.querySelector("#mapping-import-file").addEventListener("change",()=>window.__importChanges++);
   if(phase==="read") {
    const original=File.prototype.text;
    File.prototype.text=function(){
     File.prototype.text=original;
     return new Promise(resolve=>{window.__releaseImportRead=()=>original.call(this).then(resolve);});
    };
   }
  },phase);
  const input=page.locator("#mapping-import-file");
  const file={name:"synthetic.json",mimeType:"application/json",buffer:Buffer.from("{}")};
  await input.setInputFiles(file);
  if(phase==="read") {
   await expect.poll(()=>page.evaluate(()=>Boolean(window.__releaseImportRead))).toBe(true);
   expect(requests).toHaveLength(0);
  } else await expect.poll(()=>Boolean(preview)).toBe(true);
  await page.locator('#mapping-form [name="notes"]').fill("Synthetic newer draft");
  if(phase==="read") await page.evaluate(()=>window.__releaseImportRead());
  else await preview.fulfill({contentType:"application/json",body:JSON.stringify({revision:"r",import_digest:"synthetic"})});
  await expect(input).toHaveValue("");
  expect(requests).toHaveLength(phase==="read"?0:1);
  expect(requests.every(url=>url.includes("/preview"))).toBe(true);
  preview=null;
  await input.setInputFiles(file);
  await expect.poll(()=>Boolean(preview)).toBe(true);
  expect(await page.evaluate(()=>window.__importChanges)).toBe(2);
  await preview.fulfill({contentType:"application/json",body:JSON.stringify({revision:"r",import_digest:"synthetic"})});
  await expect(page.locator("#confirm-action-dialog")).toBeVisible();
  await expect(page.locator("#confirm-action-cancel")).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(page.locator("#confirm-action-dialog")).toBeHidden();
  await expect(input).toHaveValue("");
  await expect(page.locator('#mapping-form [name="notes"]')).toHaveValue("Synthetic newer draft");
  expect(requests).toHaveLength(phase==="read"?1:2);
  expect(requests.every(url=>url.includes("/preview"))).toBe(true);
  expect(errors).toEqual([]);
 });
}

for (const status of ["available", "unavailable", "unknown"]) {
 test(`bootstrap grant ${status} gates sudo writes but not off-only cleanup`, async ({page}) => {
  await page.addInitScript(status => {
    Object.defineProperty(window, "APP_BOOTSTRAP", {configurable:true, set(value) {
      const snapshot = value.snapshot;
      snapshot.selected_system_platform = snapshot.systems[0].platform = "core";
      snapshot.sources.ssh.enabled = snapshot.slots[0].led_supported = true;
      snapshot.slots[0].led_backend = "ssh";
      delete snapshot.capabilities.write_rules_installed;
      if (status !== "unknown") snapshot.capabilities.write_rules_installed = {
        status, summary: status === "available" ? "Write grants installed." : "Read-only. Rerun service-account bootstrap with write permissions.",
      };
      value.writePolicy = {enabled:true, mode:"basic"};
      Object.defineProperty(window, "APP_BOOTSTRAP", {value, configurable:true, writable:true});
    }});
  }, status);
  const errors = await openFixture(page);
  for (const selector of ['[data-led-action="CLEAR"]', '[name="clear_identify_after_save"]']) {
    await expect(page.locator(selector)).toBeVisible();
    await expect(page.locator(selector)).toBeEnabled();
  }
  for (const selector of ['[data-led-action="IDENTIFY"]', '[data-disk-inventory-sync-mode="full"]', '[data-disk-inventory-sync-mode="multipath"]']) {
    const control = page.locator(selector);
    await expect(control).toBeVisible();
    if (status === "available") await expect(control).toBeEnabled();
    else await expect(control).toBeDisabled();
  }
  const notice = page.locator("#bootstrap-write-notice");
  if (status === "available") await expect(notice).toBeHidden();
  else await expect(notice).toContainText(/rerun service-account bootstrap/i);
  await expect(page.locator('#mapping-form [name="notes"]')).toBeEnabled();
  expect(errors).toEqual([]);
 });
}

test("late LED completion cannot replace a newer shelf or its draft", async ({page}) => {
 await page.addInitScript(() => {
  Object.defineProperty(window,"APP_BOOTSTRAP",{configurable:true,set(value){
   value.writePolicy={enabled:true,mode:"network",reason:"Synthetic fixture write policy"};
   value.snapshot.capabilities.write_rules_installed = {status:"available"};
   value.snapshot.slots[0].led_supported=true;
   value.snapshot.enclosures.push({...value.snapshot.enclosures[0],id:"enc-b",label:"Second Shelf"});
   Object.defineProperty(window,"APP_BOOTSTRAP",{value,writable:true,configurable:true});
  }});
 });
 const errors=await openFixture(page);
 const original=await page.evaluate(()=>window.APP_BOOTSTRAP.snapshot);
 const next=JSON.parse(JSON.stringify(original));
 next.selected_enclosure_id="enc-b"; next.selected_enclosure_label="Second Shelf";
 next.slots[0].enclosure_id="enc-b"; next.slots[0].serial="SYNTHETIC-NEW-SHELF";
 let led;
 await page.route("**/api/slots/0/led?**",route=>{led=route;});
 await page.route("**/api/inventory?**",route=>route.fulfill({contentType:"application/json",body:JSON.stringify(next)}));
 await page.locator('[data-led-action="IDENTIFY"]').click();
 await expect.poll(async()=>({pending:Boolean(led),status:await page.locator('#status-text').textContent(),errors})).toEqual({pending:true,status:"Turning on the locate light for slot 00...",errors:[]});
 await page.locator("#enclosure-select").selectOption("enclosure:enc-b");
 await expect(page.locator("#inventory-scope-note")).toBeHidden();
 await page.locator('#slot-grid [data-slot="0"]').click();
 await page.locator('#mapping-form [name="notes"]').fill("New shelf draft");
 await led.fulfill({contentType:"application/json",body:JSON.stringify({snapshot:original})});
 await expect(page.locator("#enclosure-select")).toHaveValue("enclosure:enc-b");
 await expect(page.locator("#detail-kv-grid")).toContainText("SYNTHETIC-NEW-SHELF");
 await expect(page.locator('#mapping-form [name="notes"]')).toHaveValue("New shelf draft");
 expect(errors).toEqual([]);
});

test("a light notice stands out, survives a failed automatic refresh and leaves with the shelf", async ({page}) => {
  await page.clock.install();
  await page.addInitScript(() => {
    Object.defineProperty(window, "APP_BOOTSTRAP", {configurable: true, set(value) {
      value.writePolicy = {enabled: true, mode: "network", reason: "Synthetic fixture write policy"};
      value.snapshot.capabilities.write_rules_installed = {status: "available"};
      value.snapshot.slots[0].led_supported = true;
      value.snapshot.enclosures.push({...value.snapshot.enclosures[0], id: "enc-b", label: "Second Shelf"});
      Object.defineProperty(window, "APP_BOOTSTRAP", {value, writable: true, configurable: true});
    }});
  });
  await openFixture(page);
  const original = await page.evaluate(() => structuredClone(window.APP_BOOTSTRAP.snapshot));
  const notice = "Bay 00: the hardware reports disk SYNTHETIC-A at this light, but the page shows SYNTHETIC-B.";
  await page.route("**/api/slots/0/led?**", route => {
    const on = route.request().postDataJSON().action === "IDENTIFY";
    return route.fulfill({contentType: "application/json", body: JSON.stringify({
      ok: true, slot: 0, requested_active: on, identify_active: on, confirmed: true, ...(on ? {warning: notice} : {}),
    })});
  });
  let failing = true, failed = 0;
  await page.route("**/api/inventory?**", route => {
    if (failing) { failed++; return route.fulfill({status: 500, contentType: "application/json", body: '{"detail":"synthetic"}'}); }
    const selected = new URL(route.request().url()).searchParams.get("enclosure_id") || "enc-a";
    return route.fulfill({contentType: "application/json", body: JSON.stringify({
      ...original, selected_enclosure_id: selected, slots: original.slots.map(slot => ({...slot, enclosure_id: selected})),
    })});
  });
  const status = page.locator("#status-text"), panel = page.locator("#detail-light-notice");
  await page.locator('[data-led-action="IDENTIFY"]').click();
  await expect(status).toContainText(notice);
  await expect(panel).toHaveText(notice);
  await expect(status).toHaveCSS("color", "rgb(255, 228, 155)");
  await page.clock.fastForward(15 * 60 * 1000);
  await expect.poll(() => failed).toBeGreaterThan(0);
  await expect(status).toContainText("Refresh failed");
  await expect(panel).toHaveText(notice);
  await page.locator('[data-led-action="CLEAR"]').click();
  await expect(status).toContainText("Locate light off");
  await expect(status).not.toContainText(notice);
  await expect(panel).toBeHidden();
  failing = false;
  await page.locator('[data-led-action="IDENTIFY"]').click();
  await expect(status).toContainText(notice);
  await page.locator("#enclosure-select").selectOption("enclosure:enc-b");
  await expect(page.locator("#enclosure-select")).toHaveValue("enclosure:enc-b");
  // The clock moved, so the page may call this inventory old instead of up to date.
  await expect(status).not.toContainText(notice);
  await expect(status).not.toHaveAttribute("data-tone", "warning");
  await expect(panel).toBeHidden();
});

for (const [width, height] of [[390, 844], [1366, 768]]) {
  test(`at ${width} px the light notice is in view where the light was tapped, and only for its own bay`, async ({page}) => {
    await page.addInitScript(() => {
      Object.defineProperty(window, "APP_BOOTSTRAP", {configurable: true, set(value) {
        value.writePolicy = {enabled: true, mode: "network", reason: "Synthetic fixture write policy"};
        value.snapshot.capabilities.write_rules_installed = {status: "available"};
        value.snapshot.slots[0].led_supported = true;
        value.snapshot.slots.push({...value.snapshot.slots[0], slot: 1, slot_label: "01"});
        Object.assign(value.snapshot, {layout_rows: [[0, 1]], layout_slot_count: 2, layout_columns: 2});
        Object.defineProperty(window, "APP_BOOTSTRAP", {value, writable: true, configurable: true});
      }});
    });
    await openFixture(page);
    const original = await page.evaluate(() => structuredClone(window.APP_BOOTSTRAP.snapshot));
    await page.route("**/api/inventory?**", route => route.fulfill({contentType: "application/json", body: JSON.stringify(original)}));
    const cdp = await page.context().newCDPSession(page);
    await cdp.send("Emulation.setDeviceMetricsOverride", {width, height, deviceScaleFactor: 1, mobile: width < 500});
    const notice = "Bay 00: the hardware reports no disk at this light, but the page shows SYNTHETIC-B. "
      + "Check the serial number before you pull a drive.";
    const replies = [];
    await page.route("**/api/slots/0/led?**", route => { replies.push(route); });
    const reply = fields => replies.shift().fulfill({contentType: "application/json", body: JSON.stringify({
      ok: true, slot: 0, requested_active: true, identify_active: true, confirmed: true, ...fields,
    })});
    const tap = async () => { await button.click(); await expect.poll(() => replies.length).toBe(1); };
    const button = page.locator('[data-led-action="IDENTIFY"]'), panel = page.locator("#detail-light-notice");
    const box = locator => locator.evaluate(node => node.getBoundingClientRect().toJSON());

    expect(await page.evaluate(() => innerWidth)).toBe(width);
    // Safari has no scroll anchoring, so the page itself must keep the button still.
    await page.addStyleTag({content: "* { overflow-anchor: none; }"});
    for (const block of ["end", "center"]) {
      await page.locator("#refresh-button").evaluate(node => node.click());
      await expect(panel).toBeHidden();
      await button.evaluate((node, block) => node.scrollIntoView({block}), block);
      await tap();
      const before = await box(button);
      await reply({warning: notice});
      await expect(panel).toHaveText(notice);
      const shown = await box(panel), after = await box(button);
      expect(after.top).toBeGreaterThanOrEqual(0);
      expect(shown.top).toBeGreaterThanOrEqual(after.bottom);
      expect(shown.bottom).toBeLessThanOrEqual(height);
      expect(shown.left).toBeGreaterThanOrEqual(0);
      expect(shown.right).toBeLessThanOrEqual(width);
      if (block === "center") expect(Math.abs(after.top - before.top)).toBeLessThanOrEqual(1);
    }
    await expect(panel).toHaveCSS("color", "rgb(255, 228, 155)");
    await expect(panel).not.toHaveAttribute("aria-live");
    await expect(panel).not.toHaveAttribute("role");
    await page.emulateMedia({media: "print"});
    await expect(panel).toBeHidden();
    await page.emulateMedia({media: "screen"});

    await page.locator('#slot-grid [data-slot="1"]').click();
    await expect(panel).toBeHidden();
    // A slow reply that lands after another bay was picked stays out of that bay's panel.
    await page.locator('#slot-grid [data-slot="0"]').click();
    await tap();
    await page.locator('#slot-grid [data-slot="1"]').click();
    await reply({warning: notice});
    await expect(page.locator("#status-text")).toContainText(notice);
    await expect(panel).toBeHidden();
    // Other light warnings use the same place.
    await page.locator('#slot-grid [data-slot="0"]').click();
    await tap();
    await reply({confirmed: false});
    await expect(panel).toHaveText("The enclosure did not confirm the locate light is on for slot 00.");
    // Clicking away removes it. A reply that lands with no bay selected goes to the status line only.
    const status = page.locator("#status-text");
    await page.locator('#slot-grid [data-slot="0"]').click();
    await expect(panel).toBeHidden();
    await page.locator('#slot-grid [data-slot="0"]').click();
    await tap();
    await page.locator('#slot-grid [data-slot="0"]').click();
    await reply({warning: notice});
    await expect(status).toContainText(notice);
    await expect(panel).toBeHidden();
  });
}

const CLEAR_FAILED = "Synthetic: the light could not be turned off.";
for (const {name, lightBay = 0, lightWhen = "during the save", clears = true, warning = null, lit = true, reads = [], stays = true, last} of [
  {name: "a save on this bay that started before the light", last: "Saved mapping for slot 00."},
  {name: "a later save that leaves the light on", lightWhen: "before the save", clears: false, last: "Saved mapping for slot 00."},
  {name: "a later save that turns the light off", lightWhen: "before the save", lit: false, stays: false, last: "Saved mapping for slot 00."},
  {name: "a later save that cannot turn the light off", lightWhen: "before the save", warning: CLEAR_FAILED, last: CLEAR_FAILED},
  {name: "another bay's save and its readback", lightBay: 1, reads: [200], last: "Up to date."},
  {name: "another bay's save whose readback ends with a light warning", lightBay: 1, warning: CLEAR_FAILED, reads: [200], last: CLEAR_FAILED},
  {name: "another bay's save whose readback fails", lightBay: 1, reads: [500], last: "Refresh failed"},
  {name: "another bay's save whose readback is busy first", lightBay: 1, reads: [503, 200], last: "Up to date."},
  {name: "a readback that was running when the light replied", lightBay: 1, lightWhen: "during the readback", reads: [200], last: "Locate light on for slot 01"},
]) {
  test(`light notice and ${name}: ${stays ? "stays" : "goes"}, without scrolling`, async ({page}) => {
    await page.addInitScript(() => {
      Object.defineProperty(window, "APP_BOOTSTRAP", {configurable: true, set(value) {
        value.writePolicy = {enabled: true, mode: "network", reason: "Synthetic fixture write policy"};
        value.snapshot.capabilities.write_rules_installed = {status: "available"};
        Object.assign(value.snapshot.slots[0], {led_supported: true, mapping_revision: "a".repeat(64)});
        value.snapshot.slots.push({...value.snapshot.slots[0], slot: 1, slot_label: "01"});
        Object.assign(value.snapshot, {layout_rows: [[0, 1]], layout_slot_count: 2, layout_columns: 2});
        Object.defineProperty(window, "APP_BOOTSTRAP", {value, writable: true, configurable: true});
      }});
    });
    await openFixture(page);
    // Tall enough for the whole page: a scroll correction only runs while the light buttons are in view.
    const cdp = await page.context().newCDPSession(page);
    await cdp.send("Emulation.setDeviceMetricsOverride", {width: 1366, height: 4000, deviceScaleFactor: 1, mobile: false});
    await page.locator("#auto-refresh-toggle").uncheck();
    const original = await page.evaluate(() => structuredClone(window.APP_BOOTSTRAP.snapshot));
    // The first refresh draws the second bay.
    await page.route("**/api/inventory?**", route => route.fulfill({contentType: "application/json", body: JSON.stringify(original)}));
    await page.locator("#refresh-button").click();
    await expect(page.locator('#slot-grid [data-slot="1"]')).toBeVisible();
    await expect(page.locator("#status-text")).toHaveText("Up to date.");
    const after = structuredClone(original);
    after.slots[lightBay].identify_active = lit;
    const held = {};
    for (const [key, url] of [["save", "**/api/slots/0/mapping?**"], ["light", `**/api/slots/${lightBay}/led?**`], ["read", "**/api/inventory?**"]]) {
      await page.route(url, route => { held[key] = route; });
    }
    const pending = key => expect.poll(() => Boolean(held[key]), {timeout: 30_000}).toBe(true);
    const answer = async (key, body, code = 200) => {
      await pending(key);
      const route = held[key];
      delete held[key];
      await route.fulfill({status: code, headers: code === 503 ? {"Retry-After": "1"} : {}, contentType: "application/json", body: JSON.stringify(body)});
    };
    const notice = `Bay 0${lightBay}: the hardware reports no disk at this light, but the page shows SYNTHETIC-B.`;
    const status = page.locator("#status-text"), panel = page.locator("#detail-light-notice");
    const tapLight = async () => { await page.locator('[data-led-action="IDENTIFY"]').click(); await pending("light"); };
    const lightReply = async () => {
      await answer("light", {ok: true, slot: lightBay, requested_active: true, identify_active: true, confirmed: true, warning: notice});
      await expect(status).toContainText(notice);
      // From here on nobody taps a light, so nothing may scroll the page.
      await page.evaluate(() => {
        window.syntheticScrolls = 0;
        for (const [owner, method] of [[window, "scrollBy"], [window, "scrollTo"], [Element.prototype, "scrollIntoView"]]) {
          const native = owner[method];
          owner[method] = function (...args) { window.syntheticScrolls++; return native.apply(this, args); };
        }
      });
    };

    if (!await page.locator("#mapping-form").isVisible()) await page.locator('#slot-grid [data-slot="0"]').click();
    if (lightWhen === "before the save") {
      await tapLight();
      await lightReply();
      await expect(panel).toHaveText(notice);
    }
    await page.locator('[name="clear_identify_after_save"]').setChecked(clears);
    await page.locator('#mapping-form button[type="submit"]').click();
    await pending("save");
    if (lightBay === 1) await page.locator('#slot-grid [data-slot="1"]').click();
    if (lightWhen !== "before the save") await tapLight();
    if (lightWhen === "during the save") {
      await lightReply();
      await expect(panel).toHaveText(notice);
    }
    await answer("save", {ok: true, mapping: {slot: 0}, snapshot: after, warning});
    if (lightWhen === "during the readback") {
      await expect(page.locator("#inventory-scope-note")).toContainText("Bay assignments changed.");
      await lightReply();
    }
    for (const code of reads) await answer("read", code === 200 ? after : {detail: "Synthetic read failure"}, code);
    if (lightWhen === "during the readback") {
      await expect(page.locator("#inventory-scope-note")).toBeHidden();
      await expect(status).toContainText(notice);
    }
    await expect(status).toContainText(last);
    if (reads.at(-1) === 500) await expect(page.locator("#inventory-scope-note")).toBeVisible();
    else if (stays) await expect(panel).toBeVisible();
    await expect(panel).toHaveText(stays ? notice : "");
    if (reads.at(-1) !== 500) await expect(page.locator('[data-led-action="IDENTIFY"]')).toBeInViewport();
    expect(await page.evaluate(() => window.syntheticScrolls)).toBe(0);
  });
}

for (const underlying of ["healthy", "fault", "empty", "unknown", "unmapped"]) {
 for (const phase of ["local-toggle", "initial-prelit", "refresh-prelit",
   ...(underlying === "unknown" ? ["legacy-prelit", "invalid-prelit"] : [])]) {
  test(`confirmed locate immediately renders on and clear over ${underlying}/${phase}, including cached navigation`, async ({page}) => {
    await page.addInitScript(({underlying, phase}) => {
      Object.defineProperty(window, "APP_BOOTSTRAP", {configurable: true, set(value) {
        value.writePolicy = {enabled: true, mode: "network", reason: "Synthetic fixture write policy"};
        value.snapshot.capabilities.write_rules_installed = {status:"available"};
        Object.assign(value.snapshot.slots[0], {
          led_supported: true, state: ["initial-prelit", "legacy-prelit", "invalid-prelit"].includes(phase) ? "identify" : underlying,
          non_identify_state: phase === "legacy-prelit" ? undefined : phase === "invalid-prelit" ? "identify" : underlying,
          identify_active: ["initial-prelit", "legacy-prelit", "invalid-prelit"].includes(phase), device_name: null,
          present: underlying === "healthy", health: underlying === "fault" ? "FAULTED" : "ONLINE",
        });
        value.snapshot.enclosures.push({...value.snapshot.enclosures[0], id: "enc-b", label: "Second Shelf"});
        Object.defineProperty(window, "APP_BOOTSTRAP", {value, writable: true, configurable: true});
      }});
    }, {underlying, phase});
    const errors = await openFixture(page);
    await page.locator("#auto-refresh-toggle").uncheck();
    const original = await page.evaluate(() => structuredClone(window.APP_BOOTSTRAP.snapshot));
    const inventoryRequests = [];
    let pendingReturn;
    await page.route("**/api/inventory?**", route => {
      inventoryRequests.push(route.request().url());
      const next = structuredClone(original);
      next.selected_enclosure_id = new URL(route.request().url()).searchParams.get("enclosure_id") || "enc-a";
      next.slots[0].enclosure_id = next.selected_enclosure_id;
      if (next.selected_enclosure_id === "enc-a") {
        pendingReturn = {route, next};
        return;
      }
      return route.fulfill({contentType: "application/json", body: JSON.stringify(next)});
    });
    const writes = [];
    await page.route("**/api/slots/0/led?**", route => {
      const action = route.request().postDataJSON().action;
      writes.push(action);
      return route.fulfill({contentType: "application/json", body: JSON.stringify({
        ok: true, slot: 0, requested_active: action === "IDENTIFY", identify_active: action === "IDENTIFY", confirmed: true,
      })});
    });
    const tile = page.locator('#slot-grid [data-slot="0"]');
    if (phase === "refresh-prelit") {
      await page.route("**/api/inventory?**", route => route.fulfill({contentType: "application/json",
        body: JSON.stringify({...original, slots: original.slots.map(slot => ({...slot, state: "identify", identify_active: true}))})}));
      await page.locator("#refresh-button").click();
      await expect(page.locator("#status-text")).toHaveText("Up to date.");
      await page.unroute("**/api/inventory?**");
      await page.route("**/api/inventory?**", route => {
        inventoryRequests.push(route.request().url());
        const next = structuredClone(original);
        next.selected_enclosure_id = new URL(route.request().url()).searchParams.get("enclosure_id") || "enc-a";
        next.slots[0].enclosure_id = next.selected_enclosure_id;
        if (next.selected_enclosure_id === "enc-a") { pendingReturn = {route, next}; return; }
        return route.fulfill({contentType: "application/json", body: JSON.stringify(next)});
      });
    }
    const assertState = async state => {
      await expect(tile).toHaveClass(new RegExp(`state-${state}(?: |$)`));
      if (state === "identify") await expect(tile).toContainText("LOCATE");
      else await expect(tile).not.toContainText("LOCATE");
      await expect(page.locator("#detail-state-pill")).toHaveText(state[0].toUpperCase() + state.slice(1));
      expect(await tile.locator(".slot-status-led").evaluate(node => getComputedStyle(node).animationName))
        .toBe(state === "identify" ? "slot-led-locate" : "none");
    };
    const actions = phase === "local-toggle" ? [["IDENTIFY", "identify"], ["CLEAR", underlying]] : [["CLEAR", underlying]];
    for (const [action, state] of actions) {
      const before = inventoryRequests.length;
      await page.locator(`[data-led-action="${action}"]`).click();
      await expect(page.locator("#status-text")).toContainText("confirmed through");
      await assertState(state);
      expect(inventoryRequests).toHaveLength(before);
      await page.locator("#enclosure-select").selectOption("enclosure:enc-b");
      await expect(page.locator("#inventory-scope-note")).toBeHidden();
      pendingReturn = null;
      await page.locator("#enclosure-select").selectOption("enclosure:enc-a");
      await expect.poll(() => Boolean(pendingReturn)).toBe(true);
      await expect(page.locator("#inventory-scope-note")).toBeHidden();
      await tile.click();
      // The new inventory response is still pending: this is the cached copy.
      await assertState(state);
      Object.assign(pendingReturn.next.slots[0], {state, identify_active: state === "identify"});
      await pendingReturn.route.fulfill({contentType: "application/json", body: JSON.stringify(pendingReturn.next)});
      await expect(page.locator("#status-text")).toHaveText("Up to date.");
    }
    expect(writes).toEqual(actions.map(([action]) => action));
    expect(errors).toEqual([]);
  });
 }
}

async function openAliasFixture(page) {
  await page.addInitScript(() => {
    Object.defineProperty(window, "APP_BOOTSTRAP", {configurable: true, set(value) {
      value.writePolicy = {enabled: true, mode: "network", reason: "Synthetic fixture write policy"};
      value.snapshot.write_policy = value.writePolicy;
      value.snapshot.enclosures.push({...value.snapshot.enclosures[0], id: "enc-b", label: "Second Shelf"});
      Object.defineProperty(window, "APP_BOOTSTRAP", {value, writable: true, configurable: true});
    }});
  });
  const errors = await openFixture(page);
  await page.locator("#auto-refresh-toggle").uncheck();
  const snapshot = await page.evaluate(() => structuredClone(window.APP_BOOTSTRAP.snapshot));
  const inventory = [];
  await page.route("**/api/inventory?**", route => {
    inventory.push(route.request().url());
    const enclosureId = new URL(route.request().url()).searchParams.get("enclosure_id") || "enc-a";
    const next = structuredClone(snapshot);
    next.selected_enclosure_id = enclosureId;
    next.selected_enclosure_label = enclosureId === "enc-b" ? "Second Shelf" : snapshot.selected_enclosure_label;
    next.slots[0].enclosure_id = enclosureId;
    return route.fulfill({contentType: "application/json", body: JSON.stringify(next)});
  });
  const input = page.locator("#enclosure-alias-input");
  await page.locator("#enclosure-alias-edit-button").click();
  await input.fill("Submitted name");
  return {errors, snapshot, inventory, input};
}

async function settleAliasResponse(page, route, outcome) {
  const response = page.waitForResponse(candidate => candidate.url() === route.request().url()
    && candidate.request().method() === route.request().method());
  await route.fulfill({status: outcome === "error" ? 401 : 200, contentType: "application/json",
    body: JSON.stringify(outcome === "error" ? {detail: "Synthetic alias refusal"} : {ok: true})});
  await (await response).finished();
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
}

for (const outcome of ["success", "error"]) {
  for (const successor of ["shelf-B", "A-B-A", "later-typing", "retyped-identical-draft", "mapping-draft", "refresh"]) {
    test(`main alias stale ${outcome} preserves ${successor}`, async ({page}) => {
      const h = await openAliasFixture(page);
      let post;
      await page.route("**/api/sas-fabric/aliases?**", route => { post = route; });
      await page.locator('#enclosure-alias-form button[type="submit"]').click();
      await expect.poll(() => Boolean(post)).toBe(true);
      if (["shelf-B", "A-B-A"].includes(successor)) {
        await page.locator("#enclosure-select").selectOption("enclosure:enc-b");
        await expect(page.locator("#status-text")).toHaveText("Up to date.");
        if (successor === "A-B-A") {
          await page.locator("#enclosure-select").selectOption("enclosure:enc-a");
          await expect(page.locator("#status-text")).toHaveText("Up to date.");
        }
        // Scope loading leaves this opener disabled on the inherited source.
        // Dispatch its real registered handler without repairing that sibling bug.
        await page.locator("#enclosure-alias-edit-button").dispatchEvent("click");
        await h.input.fill("Successor name");
        await page.locator('#slot-grid [data-slot="0"]').click();
        await page.locator('#mapping-form [name="notes"]').fill("Successor bay draft");
      } else if (successor === "mapping-draft") {
        await page.locator('#mapping-form [name="notes"]').fill("Successor bay draft");
      } else if (successor === "refresh") {
        const response = page.waitForResponse(candidate => candidate.url().includes("/api/inventory?"));
        await page.locator("#refresh-button").click();
        await (await response).finished();
        await expect(page.locator("#status-text")).toHaveText("Up to date.");
      } else {
        await h.input.fill("Later name");
        if (successor === "retyped-identical-draft") await h.input.fill("Submitted name");
      }
      const value = await h.input.inputValue();
      const status = await page.locator("#status-text").textContent();
      const activeId = await page.evaluate(() => document.activeElement.id);
      const count = h.inventory.length;
      await settleAliasResponse(page, post, outcome);
      await expect(page.locator("#enclosure-alias-form")).toBeVisible();
      await expect(h.input).toHaveValue(value);
      await expect(page.locator("#status-text")).toHaveText(status);
      expect(await page.evaluate(() => document.activeElement.id)).toBe(activeId);
      expect(h.inventory).toHaveLength(count);
      if (["shelf-B", "A-B-A", "mapping-draft"].includes(successor)) {
        await expect(page.locator('#mapping-form [name="notes"]')).toHaveValue("Successor bay draft");
      }
      // A stale authentication error must not revoke the successor's controls.
      await expect(page.locator('#enclosure-alias-form button[type="submit"]')).toBeEnabled();
      expect(h.errors).toEqual([]);
    });
  }
}

test("main alias owned success reads back the source selection and closes its editor", async ({page}) => {
  const h = await openAliasFixture(page);
  await page.route("**/api/sas-fabric/aliases?**", route => route.fulfill({contentType: "application/json", body: '{"ok":true}'}));
  await page.locator('#enclosure-alias-form button[type="submit"]').click();
  await expect(page.locator("#enclosure-alias-form")).toBeHidden();
  await expect(page.locator("#status-text")).toHaveText("Up to date.");
  expect(h.inventory).toHaveLength(1);
  const params = new URL(h.inventory[0]).searchParams;
  expect(params.get("enclosure_id")).toBe("enc-a");
  expect(params.get("force")).toBe("true");
  expect(h.errors).toEqual([]);
});

for (const outcome of ["success", "error"]) {
  test(`main alias stale readback ${outcome} cannot publish into a reopened editor`, async ({page}) => {
    const h = await openAliasFixture(page);
    let readback;
    await page.route("**/api/inventory?**", route => { readback = route; });
    await page.route("**/api/sas-fabric/aliases?**", route => route.fulfill({contentType: "application/json", body: '{"ok":true}'}));
    await page.locator('#enclosure-alias-form button[type="submit"]').click();
    await expect.poll(() => Boolean(readback)).toBe(true);
    await page.locator("#enclosure-alias-edit-button").click();
    await h.input.fill("Successor readback draft");
    const status = await page.locator("#status-text").textContent();
    const response = page.waitForResponse(candidate => candidate.url() === readback.request().url());
    const staleSnapshot = structuredClone(h.snapshot);
    staleSnapshot.enclosures[0].label = "Unowned readback name";
    await readback.fulfill({status: outcome === "error" ? 500 : 200, contentType: "application/json",
      body: JSON.stringify(outcome === "error" ? {detail: "Synthetic readback refusal"} : staleSnapshot)});
    await (await response).finished();
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    await expect(h.input).toHaveValue("Successor readback draft");
    await expect(h.input).toBeFocused();
    await expect(page.locator("#enclosure-alias-form")).toBeVisible();
    await expect(page.locator("#status-text")).toHaveText(status);
    await expect(page.locator("#enclosure-select")).not.toContainText("Unowned readback name");
    // Retired readbacks must still release their own global refresh bookkeeping.
    await expect(page.locator("#refresh-countdown-label")).toHaveText("Auto refresh off");
    expect(h.errors).toEqual([]);
  });
}

// The browser runs the complete current app asset and submits its real form.
// Only the HTTP boundary is synthetic: captured writes go through MappingStore
// in a disposable directory, not through a replacement CAS implementation.
function mappingStoreFixture(directory, operation, values = {}) {
  const result = spawnSync(process.env.PYTHON || "python3", ["-B", "-c", `
import hashlib
import json
from pathlib import Path
import sys
from app.models.domain import ManualMapping
from app.services.mapping_store import MappingStore, MappingRevisionConflict
root = Path(sys.argv[1])
request = json.load(sys.stdin)
store = MappingStore(str(root / "mappings.json"))
scope = ("synthetic-system", "enc-a", 0)
def identity():
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}
before = identity()
conflict = False
if request["operation"] == "save":
    payload = request["values"]
    mapping = ManualMapping(system_id=scope[0], enclosure_id=scope[1], slot=scope[2],
                            **{key: payload.get(key) for key in
                               ("serial", "device_name", "gptid", "notes")})
    try:
        store.save_mapping(mapping, expected_revision=payload["expected_revision"])
    except MappingRevisionConflict:
        conflict = True
unchanged = identity() == before
store = MappingStore(str(root / "mappings.json"))
mapping = store.get_mapping(*scope)
print(json.dumps({"conflict": conflict, "unchanged": unchanged,
                  "revision": store.save_revision(*scope),
                  "mapping": mapping.model_dump(mode="json") if mapping else None}))
`, directory], {
    cwd: repoRoot, encoding: "utf8", input: JSON.stringify({operation, values}),
    env: {...process.env, BACKUP_CONFIG_ENABLED: "false", APP_CONFIG_PATH: path.join(directory, "absent.yaml")},
  });
  expect(result.status, result.stderr).toBe(0);
  return JSON.parse(result.stdout);
}

async function openMappingFixture(page) {
  const directory = fs.mkdtempSync(path.join(fixture.tempDir, "mapping-store-"));
  const empty = mappingStoreFixture(directory, "read");
  const original = mappingStoreFixture(directory, "save", {
    expected_revision: empty.revision, serial: "SANITIZED-MAPPING-OLD",
    device_name: "sdx", gptid: "synthetic-mapping-old", notes: "Original notes",
  });
  await page.addInitScript(original => {
    Object.defineProperty(window, "APP_BOOTSTRAP", {configurable: true, set(value) {
      value.writePolicy = {enabled: true, mode: "network", reason: "Synthetic fixture write policy"};
      Object.assign(value.snapshot.slots[0], original.mapping, {mapping_revision: original.revision});
      value.snapshot.enclosures.push({...value.snapshot.enclosures[0], id: "enc-b", label: "Second Shelf"});
      Object.defineProperty(window, "APP_BOOTSTRAP", {value, writable: true, configurable: true});
    }});
  }, original);
  const unexpected = [];
  await page.route("**/*", route => { unexpected.push(route.request().url()); return route.abort(); });
  const errors = await openFixture(page);
  expect(await page.evaluate(async () => (await fetch("/static/app.js")).text())).toBe(appSource);
  const snapshot = await page.evaluate(() => structuredClone(window.APP_BOOTSTRAP.snapshot));
  const field = name => page.locator(`#mapping-form [name="${name}"]`);
  await expect(field("serial")).toHaveValue(original.mapping.serial);
  // These tests drive permitted manual refresh, not polling of dirty drafts.
  await page.locator("#auto-refresh-toggle").uncheck();
  return {directory, original, snapshot, field, errors, unexpected};
}

function mappingSnapshot(snapshot, record) {
  const next = structuredClone(snapshot);
  Object.assign(next.slots[0], record.mapping, {mapping_revision: record.revision});
  return next;
}

async function refreshMappingFixture(page, snapshot, dirty = false) {
  await page.route("**/api/inventory?**", route => route.fulfill({
    contentType: "application/json", body: JSON.stringify(snapshot),
  }));
  await page.locator("#refresh-button").click();
  if (dirty) {
    await expect(page.locator("#confirm-action-dialog")).toBeVisible();
    await expect(page.locator("#confirm-action-cancel")).toBeFocused();
    await page.locator("#confirm-action-confirm").click();
  }
  await expect(page.locator("#status-text")).toHaveText("Up to date.");
}

for (const dirty of [false, true]) {
  test(`mapping generation ${dirty ? "dirty manual refresh retains original CAS" : "clean notes-only save cannot restore departed serial"}`, async ({page}) => {
    const h = await openMappingFixture(page);
    if (dirty) await h.field("notes").fill("Synthetic notes-only edit");
    const replacement = mappingStoreFixture(h.directory, "save", {
      expected_revision: h.original.revision, notes: "Authoritative empty bay",
    });
    expect(replacement.revision).not.toBe(h.original.revision);
    const next = mappingSnapshot(h.snapshot, replacement);
    await refreshMappingFixture(page, next, dirty);
    if (!dirty) await h.field("notes").fill("Synthetic notes-only edit");
    const writes = [];
    await page.route("**/api/slots/0/mapping?**", async route => {
      const payload = route.request().postDataJSON();
      const result = mappingStoreFixture(h.directory, "save", payload);
      writes.push({payload, result, url: route.request().url()});
      await route.fulfill({status: result.conflict ? 409 : 200, contentType: "application/json",
        body: JSON.stringify(result.conflict ? {detail: "Mapping scope revision changed before this write."}
          : {snapshot: mappingSnapshot(next, result)})});
    });
    await page.locator('#mapping-form button[type="submit"]').click();
    await expect.poll(() => writes.length).toBe(1);
    const {payload, result, url} = writes[0];
    expect(new URL(url).searchParams.get("system_id")).toBe("synthetic-system");
    expect(new URL(url).searchParams.get("enclosure_id")).toBe("enc-a");
    expect.soft(payload).toEqual({
      expected_revision: dirty ? h.original.revision : replacement.revision,
      serial: dirty ? h.original.mapping.serial : null,
      device_name: dirty ? h.original.mapping.device_name : null,
      gptid: dirty ? h.original.mapping.gptid : null,
      notes: "Synthetic notes-only edit", clear_identify_after_save: true,
    });
    expect.soft(result.conflict).toBe(dirty);
    expect.soft(result.unchanged).toBe(dirty);
    expect.soft(result.mapping.serial).toBeNull();
    expect.soft(result.mapping.notes).toBe(dirty ? "Authoritative empty bay" : "Synthetic notes-only edit");
    if (dirty) {
      await expect(page.locator("#status-text")).toContainText("Save mapping failed");
      await expect(h.field("notes")).toHaveValue("Synthetic notes-only edit");
    } else {
      await expect(page.locator("#status-text")).toContainText("Saved mapping");
      await expect(h.field("serial")).toHaveValue("");
    }
    expect(h.errors).toEqual([]);
    expect(h.unexpected).toEqual([]);
  });
}

test("mapping generation unchanged clean render does not rewrite fields or selection", async ({page}) => {
  const h = await openMappingFixture(page);
  await h.field("notes").focus();
  await h.field("notes").evaluate(node => {
    node.setSelectionRange(2, 6);
    window.__mappingValueWrites = 0;
    for (const input of document.querySelectorAll('#mapping-form input[type="text"], #mapping-form textarea')) {
      const descriptor = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input), "value");
      Object.defineProperty(input, "value", {
        get() { return descriptor.get.call(this); },
        set(value) { window.__mappingValueWrites++; descriptor.set.call(this, value); },
      });
    }
  });
  await refreshMappingFixture(page, h.snapshot);
  expect(await page.evaluate(() => window.__mappingValueWrites)).toBe(0);
  expect(await h.field("notes").evaluate(node => [node.selectionStart, node.selectionEnd])).toEqual([2, 6]);
  expect(h.errors).toEqual([]);
  expect(h.unexpected).toEqual([]);
});

test("mapping generation out-of-order refresh cannot replace newer values or CAS", async ({page}) => {
  const h = await openMappingFixture(page);
  const pending = [];
  await page.route("**/api/inventory?**", route => { pending.push(route); });
  await page.locator("#refresh-button").click();
  await expect.poll(() => pending.length).toBe(1);
  await page.locator("#refresh-button").click();
  await expect.poll(() => pending.length).toBe(2);
  const replacement = mappingStoreFixture(h.directory, "save", {
    expected_revision: h.original.revision, serial: "SANITIZED-MAPPING-NEW", notes: "New generation",
  });
  await pending[1].fulfill({contentType: "application/json", body: JSON.stringify(mappingSnapshot(h.snapshot, replacement))});
  await expect(page.locator("#status-text")).toHaveText("Up to date.");
  await pending[0].fulfill({contentType: "application/json", body: JSON.stringify(h.snapshot)});
  await expect(h.field("serial")).toHaveValue(replacement.mapping.serial);
  await h.field("notes").fill("Newest draft");
  let payload;
  await page.route("**/api/slots/0/mapping?**", route => {
    payload = route.request().postDataJSON();
    return route.fulfill({status: 409, contentType: "application/json", body: '{"detail":"Synthetic refusal"}'});
  });
  await page.locator('#mapping-form button[type="submit"]').click();
  await expect.poll(() => payload?.expected_revision).toBe(replacement.revision);
  expect(payload.serial).toBe(replacement.mapping.serial);
  expect(h.errors).toEqual([]);
  expect(h.unexpected).toEqual([]);
});

test("mapping generation navigation fences pending refresh and discards old draft authority", async ({page}) => {
  const h = await openMappingFixture(page);
  await h.field("notes").fill("Old shelf draft");
  const pending = [];
  await page.route("**/api/inventory?**", route => { pending.push(route); });
  await page.locator("#refresh-button").click();
  await expect(page.locator("#confirm-action-dialog")).toBeVisible();
  await expect(page.locator("#confirm-action-cancel")).toBeFocused();
  await page.locator("#confirm-action-confirm").click();
  await expect.poll(() => pending.length).toBe(1);
  page.once("dialog", dialog => dialog.accept());
  await page.locator("#enclosure-select").selectOption("enclosure:enc-b");
  await expect.poll(() => pending.length).toBe(2);
  let writes = 0;
  await page.route("**/api/slots/*/mapping?**", route => { writes++; return route.abort(); });
  await page.locator("#mapping-form").dispatchEvent("submit");
  expect(writes).toBe(0);
  const next = structuredClone(h.snapshot);
  next.selected_enclosure_id = "enc-b";
  next.selected_enclosure_label = "Second Shelf";
  Object.assign(next.slots[0], {enclosure_id: "enc-b", serial: "SANITIZED-SECOND-SHELF", notes: "Second shelf notes", mapping_revision: "second-shelf-revision"});
  await pending[1].fulfill({contentType: "application/json", body: JSON.stringify(next)});
  await expect(page.locator("#inventory-scope-note")).toBeHidden();
  await page.locator('#slot-grid [data-slot="0"]').click();
  await pending[0].fulfill({contentType: "application/json", body: JSON.stringify(h.snapshot)});
  await expect(h.field("serial")).toHaveValue("SANITIZED-SECOND-SHELF");
  await expect(h.field("notes")).toHaveValue("Second shelf notes");
  await h.field("notes").fill("Second shelf draft");
  let payload;
  await page.route("**/api/slots/0/mapping?**", route => {
    expect(new URL(route.request().url()).searchParams.get("enclosure_id")).toBe("enc-b");
    payload = route.request().postDataJSON();
    return route.fulfill({status: 409, contentType: "application/json", body: '{"detail":"Synthetic refusal"}'});
  });
  await page.locator('#mapping-form button[type="submit"]').click();
  await expect.poll(() => payload?.expected_revision).toBe("second-shelf-revision");
  expect(payload.serial).toBe("SANITIZED-SECOND-SHELF");
  expect(h.errors).toEqual([]);
  expect(h.unexpected).toEqual([]);
});
