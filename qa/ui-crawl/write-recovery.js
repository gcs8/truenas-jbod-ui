"use strict";

const crypto = require("node:crypto");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { stable } = require("./actuation");
const { stripKeys } = require("./driver");
const { fsyncDir, pidAlive } = require("./ledger");

const NOTES = "main.mapping.notes";
const ALIAS = "main.rename.save";
const digest = (rows) => crypto.createHash("sha256").update(JSON.stringify(stable(rows))).digest("hex");
const text = (s) => typeof s === "string" && s.length > 0 && s.length <= 256;
const storePath = (state) => state === NOTES ? "/api/mappings/export" : "/api/sas-fabric";

// Same suffix rules as resolve_physical_mapping_scope. Other compound IDs,
// including nested drawer suffixes, designate their own scope.
function mappingScope(enclosure) {
  const suffixes = ["::dell-md1280-drawer-top-42", "::dell-md1280-drawer-bottom-42"];
  const drawer = suffixes.find((suffix) => enclosure.endsWith(suffix));
  if (!drawer) return enclosure;
  const shelf = enclosure.slice(0, -drawer.length);
  return shelf && !suffixes.some((suffix) => shelf.endsWith(suffix)) ? shelf : enclosure;
}

function matchesPrior(record, rows) {
  if (!Array.isArray(rows)) return false;
  if (record.state === NOTES) return !rows.some((row) => String(row.slot) === record.object);
  const matches = rows.filter((row) => row.object_id === record.object);
  return matches.length <= 1 && matches[0]?.enclosure_id == null && (matches[0]?.label || "") === record.prior;
}

function valid(record) {
  return record?.version === 1 && Number.isSafeInteger(record.pid) && record.pid > 0 &&
    text(record.system) && text(record.enclosure) && /^[a-f0-9]{64}$/.test(record.digest) &&
    (record.state === NOTES && typeof record.object === "string" && /^\d{1,5}$/.test(record.object) && record.prior === null ||
      record.state === ALIAS && record.object === record.enclosure.split("::", 1)[0] && typeof record.prior === "string" && record.prior.length <= 256);
}

// One intent for this local account, not one per output directory. Exclusive
// creation never replaces another owner's intent. A partial file blocks too.
class WriteRecovery {
  constructor(ui) {
    this.ui = ui;
    this.file = path.join(os.homedir(), ".tnj-crawl-write.json");
    this.stopping = false;
    this.active = null;
  }

  pending() {
    return fs.lstatSync(this.file, { throwIfNoEntry: false }) !== undefined;
  }

  clear() {
    fs.unlinkSync(this.file);
    fsyncDir(path.dirname(this.file));
  }

  async run(driver, state, before, action) {
    const { bind, vars } = driver;
    const rows = before?.[storePath(state.id)];
    const notes = state.id === NOTES;
    const object = notes ? vars.slot : vars.object_id;
    const prior = notes ? null : vars.alias;
    if (this.stopping || bind.storage_view_id || !Array.isArray(rows)) throw Error("write recovery precheck refused");
    const record = { version: 1, pid: process.pid, ui: this.ui, system: bind.system_id, enclosure: bind.enclosure_id,
      state: state.id, object, prior, digest: digest(rows) };
    if (!valid(record) || new URL(this.ui).origin !== this.ui || !/^https?:/.test(this.ui)) throw Error("unbound write recovery target");
    if (!matchesPrior(record, rows)) throw Error("prior value does not match the bound store; nothing was written");
    const staging = `${this.file}.${crypto.randomUUID()}.tmp`;
    const fd = fs.openSync(staging, "wx", 0o600);
    try {
      fs.writeFileSync(fd, JSON.stringify(record));
      fs.fsyncSync(fd);
      fs.linkSync(staging, this.file); // Publish the whole record, only if absent.
      fsyncDir(path.dirname(this.file));
    } finally {
      fs.closeSync(fd);
      fs.unlinkSync(staging);
    }
    this.active = (async () => {
      const outcome = await action();
      // A timed-out forward request can arrive after an apparently clean read.
      if (outcome.wrote === false || (outcome.status === "done" && outcome.verified && outcome.semanticChecked)) this.clear();
      else return { ...outcome, status: "revert-failed", error: outcome.error || "write recovery remains pending" };
      return outcome;
    })();
    try { return await this.active; } finally { this.active = null; }
  }

  async stop() {
    this.stopping = true;
    let timer;
    try {
      if (this.active) await Promise.race([this.active, new Promise((_, reject) => {
        timer = setTimeout(() => reject(Error("write cleanup timed out")), 120_000);
      })]);
      return { ok: !this.pending() };
    } catch { return { ok: false }; } finally { clearTimeout(timer); }
  }

  // An explicit verification-only invocation after the operator has quiesced
  // outstanding requests and restored the recorded object. Never replay a POST
  // or DELETE from disk, or use a journal-supplied URL as the destination.
  async verify() {
    // Serializes verifiers so a second clear cannot unlink the next intent.
    // A verifier killed while holding this file leaves a fail-closed hold.
    const lock = `${this.file}.verify`;
    const lockFd = fs.openSync(lock, "wx", 0o600);
    try {
      const fd = fs.openSync(this.file, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
      let record;
      try {
        const stat = fs.fstatSync(fd);
        if (!stat.isFile() || stat.size > 16_384 || stat.mode & 0o077 || stat.uid !== process.getuid()) return false;
        record = JSON.parse(fs.readFileSync(fd, "utf8"));
      } finally { fs.closeSync(fd); }
      if (!valid(record) || record.ui !== this.ui || pidAlive(record.pid)) return false;
      const url = new URL(this.ui);
      if (url.origin !== this.ui || !["https:", "http:"].includes(url.protocol)) return false;
      url.pathname = storePath(record.state);
      url.search = new URLSearchParams({ system_id: record.system, enclosure_id: record.enclosure });
      const response = await fetch(url, { cache: "no-store", redirect: "error", signal: AbortSignal.timeout(30_000) });
      if (!response.ok) return false;
      const data = await response.json();
      const notes = record.state === NOTES;
      if (data.system_id !== record.system) return false;
      if (notes ? data.enclosure_id !== mappingScope(record.enclosure) : data.selected_enclosure_id !== record.enclosure) return false;
      const rows = notes ? data.mappings : data.aliases;
      if (!matchesPrior(record, rows) || digest(notes ? rows : stripKeys(rows, new Set(["updated_at"]))) !== record.digest) return false;
      this.clear();
      return true;
    } finally {
      fs.closeSync(lockFd);
      fs.unlinkSync(lock);
    }
  }
}

module.exports = { WriteRecovery };
