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
    "stored": {s.id: [s.truenas.api_key, s.ssh.password, s.bmc.password] for s in settings.systems}}))
`, config], { cwd: root, input: JSON.stringify(body), encoding: "utf8" }));
  }

  let start;
  async function open(page, testInfo, { load = "a" } = {}) {
    const config = testInfo.outputPath("config.yaml");
    fs.writeFileSync(config, JSON.stringify({ systems: [system("a"), system("b")], default_system_id: "a" }));
    fs.writeFileSync(path.join(path.dirname(config), "profiles.yaml"), JSON.stringify({ profiles: Object.entries(layouts).map(([id, rows]) => layout(id, rows)) }));
    const p = { live: [], candidates: [], posts: [], holdSaves: false, held: [], errors: [], config: (start ||= configStep(config)) };
    const state = () => ({ systems: p.config.systems, profiles: p.config.profiles, default_system_id: "a", ssh_keys: p.keys || [], admin: {}, runtime: { available: true, containers: [] },
      storage_view_templates: [{ id: "nvme-carrier-4", label: "Carrier 4", kind: "nvme_carrier", rows: 1, columns: 4, slot_count: 4 }] });
    const html = (start.html ||= renderFixture(state()));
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
        const answer = () => {
          p.config = configStep(config, body);
          if (p.config.error) return json({ detail: p.config.error }, 400);
          const row = (list) => list.find((item) => item.id === p.config.saved);
          return json({ ok: true, updated_existing: false, system: row(p.config.systems), systems: p.config.systems, profile: row(p.config.profiles), profiles: p.config.profiles });
        };
        return p.holdSaves ? void p.held.push(answer) : answer();
      }
      if (url.pathname === "/api/admin/state") return json(state());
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
    page.once("dialog", (dialog) => dialog.accept());
    await page.locator('[data-existing-system-id="b"]').click();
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
    const dialogs = [];
    let accept = false;
    page.on("dialog", async (dialog) => { dialogs.push(dialog.message()); await (accept ? dialog.accept() : dialog.dismiss()); });
    await each((box) => expect(box).toHaveAttribute("placeholder", "Saved value retained unless replaced"));
    await page.locator("#setup-system-id").fill("a2");
    await each((box) => expect(box).toHaveAttribute("placeholder", /^Enter the .+ again/));
    await each((box) => expect(box).toHaveAttribute("aria-invalid", "true"));
    // Back to the saved ID: nothing is lost, nothing to say.
    await page.locator("#setup-system-id").fill("a");
    await each((box) => expect(box).toHaveAttribute("placeholder", "Saved value retained unless replaced"));
    await p.save();
    expect(dialogs).toEqual([]);
    expect(p.posts.pop()).toMatchObject({ replace_existing: true, api_key: keep, ssh_password: keep, bmc_password: keep });

    await page.locator("#setup-system-id").fill("a2");
    await boxes.bmc.fill("synthetic-new-bmc");
    await page.locator("#setup-create-button").click();
    await expect.poll(() => dialogs.length).toBe(1);
    expect(dialogs[0]).toContain("API key and SSH password");
    expect(dialogs[0]).not.toContain("BMC password");
    expect(p.posts).toEqual([]);
    accept = true;
    await p.save();
    expect(p.posts[0]).toMatchObject({ system_id: "a2", replace_existing: false, api_key: null, ssh_password: null, bmc_password: "synthetic-new-bmc" });
    expect(p.config.stored).toMatchObject({ a: secrets, a2: ["", "", "synthetic-new-bmc"] });
    await expect(page.locator("#setup-system-id")).toHaveValue("a2");
    await expect(boxes.key).toHaveAttribute("placeholder", "Not visible to Admin");
    // The copy is a saved system now, with nothing more to leave behind.
    await p.save();
    expect(dialogs.length).toBe(2);

    await page.locator('[data-existing-system-id="a"]').click();
    await page.locator("#setup-system-id").fill("a3");
    await boxes.key.fill("synthetic-new-key");
    await boxes.ssh.fill("synthetic-new-login");
    await boxes.bmc.fill("synthetic-new-bmc");
    await p.save();
    expect(dialogs.length).toBe(2);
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
};
