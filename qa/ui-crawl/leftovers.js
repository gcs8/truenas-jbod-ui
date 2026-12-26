"use strict";

// What an earlier crawler may have left on a real system (#1117, #1118).
//
// This crawler only reads from a real system (guard.js), so a run that ends in
// any way, SIGKILL included, leaves nothing behind. Versions up to v0.24.8
// could turn on a locate light or save a probe value there, and kept a record
// of it until it was undone. A record that is still there means nobody has
// checked. The crawl then does not start and says what to look at. It only
// reads the two files: a person undoes the change in the app.

const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const WRITE_RECORD = path.join(os.homedir(), ".tnj-crawl-write.json");

// null when there is no file. A record is always an object.
function readRecord(file) {
  try {
    const record = JSON.parse(fs.readFileSync(file, "utf8"));
    return record && typeof record === "object" && !Array.isArray(record) ? record : { unreadable: true };
  } catch (error) {
    return error.code === "ENOENT" ? null : { unreadable: true };
  }
}

const place = (system, enclosure) => `system ${system || "(default)"}, enclosure ${enclosure || "(default)"}`;
const isBay = (value) => /^\d+$/.test(String(value ?? ""));

function changedValue({ state, object, system, enclosure, prior }) {
  const target = place(system, enclosure);
  if (state === "main.mapping.notes" && isBay(object)) return `the assignment and note of bay ${object}, ${target}. It had none before: clear it`;
  if (state === "main.rename.save" && object && typeof prior === "string") return `the name of enclosure ${object}, ${target}. It was ${JSON.stringify(prior)}: restore it`;
  return "a bay assignment or an enclosure name, and the record cannot be read. Look for \"UI coverage probe\" and undo it";
}

// One line per thing to check; empty when nothing was left.
function leftovers({ ledLedger = null, writeRecord = WRITE_RECORD } = {}) {
  const out = [];
  const lights = ledLedger ? readRecord(ledLedger) : null;
  if (lights && !Array.isArray(lights.armed)) {
    out.push(`${ledLedger} cannot be read; an earlier crawl may have left a locate light on. Check the lights, then delete the file.`);
  }
  for (const light of (Array.isArray(lights?.armed) && lights.armed) || []) {
    out.push(isBay(light?.slot)
      ? `An earlier crawl may have left the locate light on: bay ${light.slot}, ${place(light.system_id, light.enclosure_id)}. Turn it off in the app, then delete ${ledLedger}.`
      : `${ledLedger} has a damaged entry; an earlier crawl may have left a locate light on. Check every light, then delete the file.`);
  }
  const write = readRecord(writeRecord);
  if (write) out.push(`An earlier crawl may have changed ${changedValue(write)}, then delete ${writeRecord}.`);
  return out;
}

module.exports = { leftovers };
