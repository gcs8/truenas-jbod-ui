"use strict";

// Admin data belongs to the system or layout it was loaded for (#2037, #2002,
// #1971). Real page, scripts and config writers; made-up systems and secrets.
module.exports = function registerAdminOwnerMixups({ test, expect, root, renderFixture }) {
  const fs = require("node:fs");
  const path = require("node:path");
  const { execFileSync } = require("node:child_process");
  const keep = "__TRUENAS_JBOD_KEEP_EXISTING_VALUE__";
  const secrets = ["synthetic-api-key", "synthetic-ssh-login", "synthetic-bmc-login"];
  const system = (id) => ({
    id, label: id.toUpperCase(), default_profile_id: `layout-${id}`,
    truenas: { platform: "scale", host: `https://${id}.example.test`, api_key: secrets[0] },
    ssh: { enabled: true, host: `${id}.example.test`, user: "reader", key_path: "", password: secrets[1] },
    bmc: { enabled: true, host: `bmc-${id}.example.test`, username: "reader", password: secrets[2] },
    view_order: [`view:${id}-one`, `view:${id}-two`],
    storage_views: ["one", "two"].map((view, index) => ({ id: `${id}-${view}`, label: `${id} ${view}`, kind: "nvme_carrier", template_id: "nvme-carrier-4", order: (index + 1) * 10 })),
  });
  const layout = (id, slot_layout) => ({
    id, label: id, face_style: "front-drive", latch_edge: "bottom", rows: slot_layout.length, columns: slot_layout[0].length, slot_layout,
    slot_hints: { 0: [`hint-${id}`] },
  });
  const layouts = { "layout-a": [[3, 1], [0, 2]], "layout-b": [[2, 0], [3, 1]], "layout-wide": [[3, 0, 2, 1]] };

  // One step of the real config writers; answers with what Admin's own state route serializes.
  function configStep(config, body = null) {
    return JSON.parse(execFileSync(process.env.PYTHON || "python", ["-c", `
import json, os, sys
from pathlib import Path
from admin_service.route_support import serialize_profiles, serialize_systems
from app.config import load_settings
from app.models.domain import EnclosureProfileRequest, SystemSetupRequest
from app.services.profile_builder import ProfileBuilderService
from app.services.system_setup import SystemSetupService
os.environ.clear()
os.environ["APP_CONFIG_PATH"] = sys.argv[1]
settings = load_settings(create_directories=False)
body, saved, error = json.load(sys.stdin), None, None
try:
    if body and "source_profile_id" in body:
        saved = ProfileBuilderService(sys.argv[1], settings.paths.profile_file).save_profile(EnclosureProfileRequest.model_validate(body), settings)[0].id
    elif body:
        saved = SystemSetupService(sys.argv[1]).save_system(SystemSetupRequest.model_validate(body))[0].id
except ValueError as exc:
    error = str(exc)
settings = load_settings(create_directories=False)
print(json.dumps({"saved": saved, "error": error, "systems": serialize_systems(settings), "profiles": serialize_profiles(settings),
    "stored": {s.id: [s.truenas.api_key, s.ssh.password, s.bmc.password] for s in settings.systems},
    "more": {s.id: [s.truenas.api_password, s.ssh.sudo_password] for s in settings.systems}}))
`, config], { cwd: root, input: JSON.stringify(body), encoding: "utf8" }));
  }

  let start;
  async function open(page, testInfo, { load = "a", keys = null, edit = null } = {}) {
    const systems = [system("a"), system("b")];
    edit?.(systems[0]);
    const config = testInfo.outputPath("config.yaml");
    fs.writeFileSync(config, JSON.stringify({ systems, default_system_id: "a" }));
    fs.writeFileSync(path.join(path.dirname(config), "profiles.yaml"), JSON.stringify({ profiles: Object.entries(layouts).map(([id, rows]) => layout(id, rows)) }));
    const p = { live: [], candidates: [], posts: [], holdSaves: false, held: [], errors: [], keys, config: edit ? configStep(config) : (start ||= configStep(config)) };
    const state = () => ({ systems: p.config.systems, profiles: p.config.profiles, default_system_id: "a", ssh_keys: p.keys || [], admin: {}, runtime: { available: true, containers: [] },
      storage_view_templates: [{ id: "nvme-carrier-4", label: "Carrier 4", kind: "nvme_carrier", rows: 1, columns: 4, slot_count: 4 }] });
    const html = edit || keys ? renderFixture(state()) : (start.html ||= renderFixture(state()));
    secrets.forEach((secret) => expect(html).not.toContain(secret));
    page.on("pageerror", (error) => p.errors.push(error.message));
    await page.route("**/*", async (route) => {
      const url = new URL(route.request().url());
      const json = (body, status = 200) => route.fulfill({ status, json: body });
      if (url.pathname === "/") return route.fulfill({ contentType: "text/html", body: html });
      if (url.pathname.startsWith("/static/")) {
        const file = url.pathname === "/static/admin.js" && process.env.ADMIN_DRAFT_SCRIPT ? path.resolve(process.env.ADMIN_DRAFT_SCRIPT) : path.join(root, "admin_service", url.pathname);
        return fs.existsSync(file) ? route.fulfill({ path: file }) : route.fulfill({ status: 404, body: "" });
      }
      const discovery = { "/api/admin/storage-views/live-enclosures": p.live, "/api/admin/storage-views/candidates": p.candidates }[url.pathname];
      if (discovery) return void discovery.push({ system: url.searchParams.get("system_id"), respond: json });
      if (url.pathname === "/api/admin/ssh-keys/generate") {
        const { name } = route.request().postDataJSON();
        p.keys = [{ name, algorithm: "ssh-ed25519", fingerprint: "SHA256:synthetic", private_path: `/synthetic/${name}`, runtime_private_path: `/synthetic/${name}`, public_key: "synthetic" }];
        return json({ ok: true, key: p.keys[0], keys: p.keys });
      }
      if (route.request().method() === "POST" && ["/api/admin/system-setup", "/api/admin/profiles"].includes(url.pathname)) {
        const body = route.request().postDataJSON();
        p.posts.push(body);
        const answer = (refusal = null) => {
          if (refusal) return json({ detail: refusal }, 400);
          p.config = configStep(config, body);
          if (p.config.error) return json({ detail: p.config.error }, 400);
          const row = (list) => list.find((item) => item.id === p.config.saved);
          const { id, label, platform } = row(p.config.systems) || {};
          return json({ ok: true, updated_existing: false, system: { id, label, platform }, systems: p.config.systems, profile: row(p.config.profiles), profiles: p.config.profiles });
        };
        return p.holdSaves ? void p.held.push(answer) : answer();
      }
      if (url.pathname === "/api/admin/state") return p.stateFails ? json({ detail: "Synthetic timeout" }, 503) : json(state());
      return json({ keys: p.keys || [], artifacts: [], orphaned_systems: [], content: "" });
    });
    await page.goto("https://admin.example.test/");
    if (load) await page.locator(`[data-existing-system-id="${load}"]`).click();
    p.shelf = (id, profile_id = `layout-${id}`) => ({ system_id: id, enclosures: [{ id: `shelf-${id}`, label: `Shelf ${id}`, profile_id }], automatic_view_order: [`enclosure:shelf-${id}`, `view:${id}-one`, `view:${id}-two`] });
    p.request = async (list, index) => { await expect.poll(() => list.length).toBeGreaterThan(index); return list[index]; };
    p.save = async () => { await page.locator("#setup-create-button").click(); await expect(page.locator("#setup-create-button")).toBeEnabled(); };
    return p;
  }
  const settle = (page) => page.evaluate(() => new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve))));

  test("owner mixups: a blank draft never asks for another system's drives (#2037)", async ({ page }, testInfo) => {
    const p = await open(page, testInfo);
    await (await p.request(p.live, 0)).respond(p.shelf("a"));
    const late = await p.request(p.candidates, 0);
    await page.locator("#existing-system-reset-button").click();
    await expect(page.locator("#existing-system-select")).toHaveValue("a");
    const before = [p.live.length, p.candidates.length];
    const addView = async () => {
      await page.locator("#setup-storage-view-template").selectOption("nvme-carrier-4");
      await page.locator("#setup-storage-view-add-button").click();
      await settle(page);
    };
    await addView();
    // An ID that is typed, or typed through, is not a loaded system either.
    await page.locator("#setup-system-id").fill("b");
    await addView();
    await late.respond({ system_id: "a", candidates: [{ candidate_id: "late", label: "Late A", recommended_binding: { serials: ["SANITIZED-A"] } }] });
    await settle(page);
    expect([p.live.length, p.candidates.length]).toEqual(before);
    await expect(page.locator("#setup-storage-view-candidates-help")).toContainText("open a saved one first");
    await expect(page.locator("#setup-storage-view-candidates-add-all-button")).toBeDisabled();
    await expect(page.locator("#setup-storage-view-serials")).toHaveValue("");
    // A system that is loaded is asked for as before.
    await page.locator('[data-existing-system-id="b"]').click();
    await expect(page.locator("#backup-unpaused-restore-dialog")).toBeVisible();
    await page.locator("#backup-unpaused-restore-confirm").click();
    expect((await p.request(p.candidates, before[1])).system).toBe("b");
    expect(p.errors).toEqual([]);
  });

  for (const outcome of ["loading", "failed", "wrong system"]) {
    test(`owner mixups: A's shelf stays out of B's order and choices while B is ${outcome} (#2002)`, async ({ page }, testInfo) => {
      const p = await open(page, testInfo);
      await (await p.request(p.live, 0)).respond(p.shelf("a", "layout-wide"));
      const order = page.locator("#setup-view-order-list");
      await expect(order).toContainText("Shelf a");
      await expect(page.locator('#setup-storage-view-template option[value="profile:layout-wide"]')).toHaveCount(0);
      // The same system keeps its shelf while it is read again.
      await page.locator("#refresh-state-button").click();
      const again = await p.request(p.live, 1);
      await expect(order).toContainText("Shelf a");
      await page.locator('[data-existing-system-id="b"]').click();
      const b = await p.request(p.live, 2);
      expect(b.system).toBe("b");
      await again.respond(p.shelf("a", "layout-wide"));
      if (outcome === "failed") await b.respond({ detail: "Synthetic timeout" }, 503);
      if (outcome === "wrong system") await b.respond(p.shelf("a", "layout-wide"));
      await expect(page.locator("#setup-storage-view-help")).toContainText(outcome === "loading" ? "Checking what b" : "Could not check what b");
      await settle(page);
      await expect(order).not.toContainText("Shelf a");
      await expect(page.locator('#setup-storage-view-template option[value="profile:layout-wide"]')).toHaveCount(1);
      await order.locator('[data-view-order-key="view:b-one"][data-view-order-action="down"]').click();
      await p.save();
      expect(p.posts[0].view_order).toEqual(["view:b-two", "view:b-one"]);
      expect(p.errors).toEqual([]);
    });
  }

  for (const [name, other, id, loadOther, expected] of [
    ["a copy keeps A after B of the same size is selected", "layout-b", "copy", false, "layout-a"],
    ["a copy keeps A after B of another size is selected", "layout-wide", "copy", false, "layout-a"],
    ["an edit of A keeps A", "layout-b", "layout-a", false, "layout-a"],
    ["loading B gives B", "layout-b", "copy", true, "layout-b"],
  ]) {
    test(`owner mixups: ${name} (#2002)`, async ({ page }, testInfo) => {
      const p = await open(page, testInfo, { load: "" });
      await page.locator('[data-admin-view-button="builder"]').click();
      const card = (profile) => page.locator(`#profile-catalog [data-profile-id="${profile}"]`).click();
      await card("layout-a");
      await page.locator("#profile-builder-load-button").click();
      await card(other);
      if (loadOther) await page.locator("#profile-builder-load-button").click();
      await page.locator("#profile-builder-id").fill(id);
      const bays = () => page.locator("#profile-builder-preview-grid .profile-preview-row").evaluateAll((rows) => rows.map((row) => [...row.querySelectorAll(".profile-preview-cell")].map((cell) => Number(cell.textContent.match(/\d+/)[0]))));
      const previewed = await bays();
      await page.locator("#profile-builder-save-button").click();
      await expect(page.locator("#admin-status-banner")).toContainText(/(Saved|Updated) custom profile/);
      const saved = p.config.profiles.find((profile) => profile.id === id);
      expect({ rows: saved.slot_layout, hints: saved.slot_hints, previewed }).toEqual({ rows: layouts[expected], hints: { 0: [`hint-${expected}`] }, previewed: layouts[expected] });
      expect(p.errors).toEqual([]);
    });
  }

  test("owner mixups: a draft whose layout is gone is not saved as another one (#2002)", async ({ page }, testInfo) => {
    const p = await open(page, testInfo, { load: "" });
    await page.locator('[data-admin-view-button="builder"]').click();
    await page.locator('#profile-catalog [data-profile-id="layout-a"]').click();
    await page.locator("#profile-builder-load-button").click();
    p.config = { ...p.config, profiles: p.config.profiles.filter((profile) => profile.id !== "layout-a") };
    await page.locator("#refresh-state-button").click();
    await expect(page.locator("#profile-builder-preview-summary")).toContainText("is gone. Pick another one");
    await page.locator("#profile-builder-save-button").click();
    await expect(page.locator("#admin-status-banner")).toContainText("is gone. Pick another one");
    expect(p.posts).toEqual([]);
    expect(p.errors).toEqual([]);
  });

  test("owner mixups: a new system can be saved twice, and later typing keeps the form (#1971)", async ({ page }, testInfo) => {
    for (const [typed, saved] of [["", "archive-core"], ["Second Core", "second-core"]]) {
      const p = await open(page, testInfo, { load: "" });
      await page.locator("#setup-system-label").fill("Archive Core");
      await page.locator("#setup-system-id").fill(typed);
      await page.locator("#setup-truenas-host").fill("https://new.example.test");
      await page.locator("#setup-api-key").fill(secrets[0]);
      await p.save();
      await expect(page.locator("#setup-system-id")).toHaveValue(saved);
      await expect(page.locator("#setup-create-button")).toHaveText("Save changes");
      await page.locator("#setup-api-key").fill("");
      await page.locator("#setup-system-label").fill("Renamed Core");
      await p.save();
      expect(p.config.error).toBe(null);
      expect(p.posts[1]).toMatchObject({ system_id: saved, replace_existing: true, clone_source_system_id: null, api_key: keep });
      expect(p.config.systems.filter((item) => item.label === "Renamed Core").map((item) => item.id)).toEqual([saved]);
      expect(p.config.stored[saved][0]).toBe(secrets[0]);
      await page.unrouteAll();
    }
    const p = await open(page, testInfo, { load: "" });
    p.holdSaves = true;
    await page.locator("#setup-system-label").fill("Archive Core");
    await page.locator("#setup-truenas-host").fill("https://new.example.test");
    await page.locator("#setup-create-button").click();
    await expect.poll(() => p.held.length).toBe(1);
    await page.locator("#setup-system-label").fill("Another box");
    await p.held[0]();
    await expect(page.locator("#setup-create-button")).toBeEnabled();
    await expect(page.locator("#setup-system-id")).toHaveValue("");
    expect(p.errors).toEqual([]);
  });

  test("owner mixups: a new ID says which saved secrets it leaves behind (#1971)", async ({ page }, testInfo) => {
    const p = await open(page, testInfo);
    const boxes = { key: page.locator("#setup-api-key"), ssh: page.locator("#setup-ssh-password"), bmc: page.locator("#setup-bmc-password") };
    const each = async (check) => { for (const box of Object.values(boxes)) await check(box); };
    const confirmDialog = page.locator("#backup-unpaused-restore-dialog");
    await each((box) => expect(box).toHaveAttribute("placeholder", "Saved value retained unless replaced"));
    await page.locator("#setup-system-id").fill("a2");
    await each((box) => expect(box).toHaveAttribute("placeholder", /^Enter the .+ again/));
    await each((box) => expect(box).toHaveAttribute("aria-invalid", "true"));
    // Back to the saved ID: nothing is lost, nothing to say.
    await page.locator("#setup-system-id").fill("a");
    await each((box) => expect(box).toHaveAttribute("placeholder", "Saved value retained unless replaced"));
    await p.save();
    await expect(confirmDialog).toBeHidden();
    expect(p.posts.pop()).toMatchObject({ replace_existing: true, api_key: keep, ssh_password: keep, bmc_password: keep });

    await page.locator("#setup-system-id").fill("a2");
    await boxes.bmc.fill("synthetic-new-bmc");
    await page.locator("#setup-create-button").click();
    await expect(confirmDialog).toBeVisible();
    await expect(page.locator("#backup-unpaused-restore-cancel")).toBeFocused();
    await expect(page.locator("#backup-unpaused-restore-risk")).toContainText("API key and SSH password");
    await expect(page.locator("#backup-unpaused-restore-risk")).not.toContainText("BMC password");
    await page.locator("#backup-unpaused-restore-cancel").click();
    await expect(confirmDialog).toBeHidden();
    expect(p.posts).toEqual([]);
    await page.locator("#setup-create-button").click();
    await expect(confirmDialog).toBeVisible();
    await page.locator("#backup-unpaused-restore-confirm").click();
    await expect.poll(() => p.posts.length).toBe(1);
    await expect(page.locator("#setup-create-button")).toBeEnabled();
    expect(p.posts[0]).toMatchObject({ system_id: "a2", replace_existing: false, api_key: null, ssh_password: null, bmc_password: "synthetic-new-bmc" });
    expect(p.config.stored).toMatchObject({ a: secrets, a2: ["", "", "synthetic-new-bmc"] });
    await expect(page.locator("#setup-system-id")).toHaveValue("a2");
    await expect(boxes.key).toHaveAttribute("placeholder", "Not visible to Admin");
    // The copy is a saved system now, with nothing more to leave behind.
    await p.save();
    await expect(confirmDialog).toBeHidden();

    await page.locator('[data-existing-system-id="a"]').click();
    await page.locator("#setup-system-id").fill("a3");
    await boxes.key.fill("synthetic-new-key");
    await boxes.ssh.fill("synthetic-new-login");
    await boxes.bmc.fill("synthetic-new-bmc");
    await p.save();
    await expect(confirmDialog).toBeHidden();
    expect(p.config.stored.a3).toEqual(["synthetic-new-key", "synthetic-new-login", "synthetic-new-bmc"]);
    expect(p.errors).toEqual([]);
  });

  test("owner mixups: SSH is not saved on without the key that was asked for (#1971)", async ({ page }, testInfo) => {
    const p = await open(page, testInfo, { load: "" });
    await page.locator("#setup-system-label").fill("Keyed");
    await page.locator("#setup-truenas-host").fill("https://new.example.test");
    await page.locator("#setup-ssh-enabled").check();
    const banner = page.locator("#admin-status-banner");
    for (const [mode, words] of [["generate", "Press Create key first"], ["reuse", "Choose or create an SSH key first"]]) {
      await page.locator("#setup-ssh-key-mode").selectOption(mode);
      await page.locator("#setup-create-button").click();
      await expect(banner).toContainText(words);
    }
    expect(p.posts).toEqual([]);
    await page.locator("#setup-ssh-key-mode").selectOption("generate");
    await page.locator("#setup-generate-key-button").click();
    await expect(page.locator("#setup-ssh-key-path")).toHaveValue(/^\/synthetic\//);
    await p.save();
    expect(p.posts[0].ssh_key_path).toMatch(/^\/synthetic\//);
    expect(p.errors).toEqual([]);
  });

  const listed = { name: "id_system_a", algorithm: "ssh-ed25519", fingerprint: "SHA256:synthetic", private_path: "/synthetic/id_system_a", runtime_private_path: "/synthetic/id_system_a", public_key: "synthetic" };
  const saved = "Saved value retained unless replaced";

  for (const [name, savedPath, shownMode] of [["a new system", null, "reuse"], ["a saved key", listed.private_path, "reuse"], ["a typed path", "/synthetic/typed", "manual"]]) {
    test(`owner mixups: Create a new key never saves another key (${name}, #1971)`, async ({ page }, testInfo) => {
      const p = await open(page, testInfo, { keys: [listed], edit: (a) => { a.ssh.key_path = savedPath || ""; } });
      const [mode, box, banner] = ["#setup-ssh-key-mode", "#setup-ssh-key-path", "#admin-status-banner"].map((id) => page.locator(id));
      if (!savedPath) {
        await page.locator("#existing-system-reset-button").click();
        await page.locator("#setup-system-label").fill("Fresh");
        await page.locator("#setup-truenas-host").fill("https://fresh.example.test");
        await page.locator("#setup-ssh-enabled").check();
      }
      // A new system starts with the first key of the list, a saved one with its own.
      await expect(mode).toHaveValue(shownMode);
      await expect(box).toHaveValue(savedPath || listed.private_path);
      if (savedPath) {
        await p.save();
        expect(p.config.systems[0].ssh_key_path).toBe(savedPath);
      }
      const before = p.posts.length;
      await mode.selectOption("generate");
      await expect(box).toHaveValue(savedPath || "");
      await page.locator("#setup-create-button").click();
      await expect(banner).toContainText("Press Create key first");
      expect(p.posts.length).toBe(before);
      if (savedPath) {
        // With SSH off there is no key to make, and the saved one stays.
        await page.locator("#setup-ssh-enabled").uncheck();
        await p.save();
        expect(p.config.systems[0].ssh_key_path).toBe(savedPath);
        await page.locator("#setup-ssh-enabled").check();
      }
      await mode.selectOption(shownMode);
      await expect(box).toHaveValue(savedPath || listed.private_path);
      await p.save();
      expect(p.posts.pop().ssh_key_path).toBe(savedPath || listed.private_path);
      expect(p.errors).toEqual([]);
    });
  }

  test("owner mixups: a changed ID is a new system without the old shelves and drives (#2002)", async ({ page }, testInfo) => {
    const p = await open(page, testInfo, { edit: (a) => {
      a.view_order = ["view:a-one", "enclosure:shelf-a", "view:a-two"];
      a.storage_views[0].binding = { mode: "serial", serials: ["SANITIZED-SAVED"] };
    } });
    const [id, order, serials, addAll, wide] = ["#setup-system-id", "#setup-view-order-list", "#setup-storage-view-serials", "#setup-storage-view-candidates-add-all-button", '#setup-storage-view-template option[value="profile:layout-wide"]'].map((name) => page.locator(name));
    const drives = async (request) => request.respond({ system_id: "a", candidates: [{ candidate_id: "own", label: "Own A", recommended_binding: { serials: ["SANITIZED-A"] } }] });
    const shown = async (yes) => {
      await (yes ? expect(order) : expect(order).not).toContainText("Shelf a");
      await expect(wide).toHaveCount(yes ? 0 : 1);
      await expect(addAll).toBeEnabled({ enabled: yes });
    };
    await (await p.request(p.live, 0)).respond(p.shelf("a", "layout-wide"));
    await drives(await p.request(p.candidates, 0));
    await shown(true);
    await serials.fill("SANITIZED-SAVED\nSANITIZED-TYPED");
    await id.fill("a2");
    await shown(false);
    let asked = [p.live.length, p.candidates.length];
    await page.locator("#setup-storage-view-template").selectOption("nvme-carrier-4");
    await page.locator("#refresh-state-button").click();
    await expect(page.locator("#admin-status-banner")).toContainText("Refreshed");
    await settle(page);
    expect([p.live.length, p.candidates.length]).toEqual(asked);
    // The old ID brings its shelves and drives back; nothing typed is lost.
    await id.fill("a");
    await (await p.request(p.live, asked[0])).respond(p.shelf("a", "layout-wide"));
    await drives(await p.request(p.candidates, asked[1]));
    await shown(true);
    await expect(serials).toHaveValue("SANITIZED-SAVED\nSANITIZED-TYPED");
    await page.locator("#setup-bmc-enabled").uncheck();
    await id.fill("a2");
    await shown(false);
    await order.locator('[data-view-order-key="view:a-one"][data-view-order-action="down"]').click();
    for (let round = 0; round < 2; round += 1) {
      if (round === 0) {
        await page.locator("#setup-create-button").click();
        await expect(page.locator("#backup-unpaused-restore-dialog")).toBeVisible();
        await page.locator("#backup-unpaused-restore-confirm").click();
        await expect.poll(() => p.posts.length).toBeGreaterThan(0);
        await expect(page.locator("#setup-create-button")).toBeEnabled();
      } else {
        await p.save();
      }
      expect(p.config.error).toBe(null);
      const copy = p.config.systems.find((item) => item.id === "a2");
      expect(copy.view_order).toEqual(["view:a-two", "view:a-one"]);
      expect(copy.storage_views[0].binding.serials).toEqual(["SANITIZED-SAVED", "SANITIZED-TYPED"]);
    }
    expect(p.config.systems[0].view_order).toEqual(["view:a-one", "enclosure:shelf-a", "view:a-two"]);
    expect(p.errors).toEqual([]);
  });

  test("owner mixups: saved secrets leave the boxes, unsaved text stays (#1971)", async ({ page }, testInfo) => {
    const p = await open(page, testInfo);
    const ids = ["api-key", "api-password", "ssh-password", "ssh-sudo-password", "bmc-password"];
    const boxes = ids.map((name) => page.locator(`#setup-${name}`));
    const confirmDialog = page.locator("#backup-unpaused-restore-dialog");
    const type = async (word) => { for (const [index, box] of boxes.entries()) await box.fill(`synthetic-${word}-${ids[index]}`); };
    const values = () => Promise.all(boxes.map((box) => box.inputValue()));
    const stored = () => [p.config.stored.a[0], p.config.more.a[0], p.config.stored.a[1], p.config.more.a[1], p.config.stored.a[2]];
    const typed = (word) => ids.map((name) => `synthetic-${word}-${name}`);

    p.holdSaves = true;
    await type("refused");
    await page.locator("#setup-create-button").click();
    await expect.poll(() => p.held.length).toBe(1);
    await p.held[0]("Synthetic refusal");
    await expect(page.locator("#admin-status-banner")).toContainText("System setup failed");
    expect(await values()).toEqual(typed("refused"));

    // Text typed while the save runs belongs to the next save.
    await page.locator("#setup-create-button").click();
    await expect.poll(() => p.held.length).toBe(2);
    await boxes[0].fill("synthetic-later-api-key");
    await p.held[1]();
    await expect(page.locator("#setup-create-button")).toBeEnabled();
    await expect(boxes[0]).toHaveValue("synthetic-later-api-key");

    p.holdSaves = false;
    p.stateFails = true;
    await type("new");
    await p.save();
    expect(await values()).toEqual(["", "", "", "", ""]);
    for (const box of boxes) await expect(box).toHaveAttribute("placeholder", saved);
    expect(stored()).toEqual(typed("new"));
    // Also when the page could not refresh after that save.
    await p.save();
    expect(p.config.error).toBe(null);
    expect(stored()).toEqual(typed("new"));

    await page.locator("#setup-system-id").fill("a2");
    const posts = p.posts.length;
    // The server never saves a BMC without its password, so that one is asked for at its field first.
    await page.locator("#setup-create-button").click();
    await expect(boxes[4]).toHaveAttribute("aria-invalid", "true");
    await expect(confirmDialog).toBeHidden();
    expect(p.posts.length).toBe(posts);
    await boxes[4].fill("synthetic-bmc-for-a2");
    await page.locator("#setup-create-button").click();
    await expect(confirmDialog).toBeVisible();
    await expect(page.locator("#backup-unpaused-restore-risk")).toContainText("API key, SSH password and sudo password");
    await page.keyboard.press("Escape");
    await expect(confirmDialog).toBeHidden();
    expect(p.posts.length).toBe(posts);
    expect(p.errors).toEqual([]);
  });

  test("owner mixups: a copy asks only for secrets it uses (#1971)", async ({ page }, testInfo) => {
    const p = await open(page, testInfo, { edit: (a) => { a.ssh.sudo_password = "synthetic-sudo"; a.truenas.api_password = "synthetic-qs"; } });
    const note = page.locator("#setup-api-secret-reentry-note");
    const [ssh, bmc, platform] = ["#setup-ssh-enabled", "#setup-bmc-enabled", "#setup-platform"].map((id) => page.locator(id));
    await page.locator("#setup-system-id").fill("a2");
    await expect(note).toContainText("saved API key, SSH password, sudo password and BMC password can't");
    await bmc.uncheck();
    await expect(note).toContainText("saved API key, SSH password and sudo password can't");
    await expect(page.locator("#setup-bmc-password")).toHaveAttribute("placeholder", "");
    await ssh.uncheck();
    await expect(note).toContainText("saved API key can't");
    for (const [name, words] of [["quantastor", "saved API password can't"], ["linux", ""], ["ipmi", "saved BMC password can't"], ["proxmox", ""], ["core", "saved API key and BMC password can't"]]) {
      await platform.selectOption(name);
      await (words ? expect(note).toContainText(words) : expect(note).toBeEmpty());
    }
    expect(p.errors).toEqual([]);
  });

  test("owner mixups: another system starts without the last one's setup leftovers (#2002)", async ({ page }, testInfo) => {
    const p = await open(page, testInfo);
    await page.locator("#setup-ssh-key-mode").selectOption("generate");
    await expect(page.locator("#setup-generate-key-name")).toHaveValue("id_a");
    await page.locator("#setup-system-id").fill("a2");
    await expect(page.locator("#setup-generate-key-name")).toHaveValue("id_a2");
    await page.locator("#setup-bootstrap-user").evaluate((field) => { field.value = "admin-of-a"; });
    await page.locator("#setup-tls-inspection-result").evaluate((line) => { line.textContent = "Inspected a.example.test."; });
    await page.locator('[data-existing-system-id="b"]').click();
    await expect(page.locator("#backup-unpaused-restore-dialog")).toBeVisible();
    await page.locator("#backup-unpaused-restore-confirm").click();
    await page.locator("#setup-ssh-key-mode").selectOption("generate");
    await expect(page.locator("#setup-generate-key-name")).toHaveValue("id_b");
    await expect(page.locator("#setup-bootstrap-user")).toHaveValue("root");
    await expect(page.locator("#setup-tls-inspection-result")).toContainText("Shows the certificate the server sends");
    expect(p.errors).toEqual([]);
  });
};
