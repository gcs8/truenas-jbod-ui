#!/usr/bin/env node
"use strict";

// Independent identify-light watchdog for the UI coverage crawler (#1117).
//
// Started detached, in its own session, by scripts/ui_crawl.js before any
// IDENTIFY can leave the browser (the ledger refuses to arm without a live
// heartbeat from this process). It shares nothing with the crawler but the
// ledger file and the target URL, so it keeps working when the crawler is
// SIGKILLed, crashes or hangs:
//
//   - every poll it writes a heartbeat next to the ledger, stamped with the
//     monotonic clock and the boot id (the crawler and its supervisor judge
//     liveness by that stamp, never by the wall clock);
//   - a lease whose expiry has passed (judged on the monotonic clock, so a
//     backward wall-clock step or an edited ISO deadline cannot extend it), or
//     whose owner PID has gone, is turned off out of band (CLEAR on the exact
//     system/enclosure/bay, then a fresh inventory read must show it off).
//     Identify time is therefore capped by the lease even while the crawler
//     is alive but stuck;
//   - a cleared lease whose owner is still alive stays in the ledger (the
//     final sweep disarms it after settled readback) and is re-checked, so
//     an IDENTIFY still in flight when the lease expired cannot leave the
//     light on;
//   - once the owner is gone, each remaining lease is cleared, re-verified
//     after a settle period (a request the dead crawler left in flight may
//     land late), and only removed if the request was acknowledged;
//   - it exits when the owner is gone and the ledger holds nothing of its
//     owner's, writing led-watchdog.json in --out (exit 0), or after
//     a bounded recovery window after owner death with any unresolved leases
//     (exit 3, ledger retained for operator reconciliation).
//
//   node qa/ui-crawl/led-watchdog.js --ledger FILE --owner PID --out DIR
//        [--poll-ms 1000] [--settle-ms 15000] [--recheck-ms 5000]
//        [--verify-ms 45000] [--max-life-ms 1800000]

const fs = require("node:fs");
const path = require("node:path");
const {
  LedLedger, clearAndVerify, readIdentify, pidAlive, targetOf, writeDurable, monoNow, bootId, leaseExpired, keyOf, acknowledged,
  clearOperationBudgetMs, activeClearingOwner, EMPTY_CLEARING_CLAIM, DEFAULT_CLEAR_REQUEST_MS, DEFAULT_CLEAR_ATTEMPTS,
} = require("./ledger");

const EMPTY_WATCHDOG_CLEARING = Object.freeze({
  watchdogClearingAt: null,
  watchdogClearingMono: null,
  watchdogClearingStartedMono: null,
  watchdogClearingBootId: null,
  watchdogClearingRequestId: null,
});

function parseArgs(argv) {
  const args = { pollMs: 1000, settleMs: 15_000, recheckMs: 5000, verifyMs: 45_000, requestMs: DEFAULT_CLEAR_REQUEST_MS, maxLifeMs: 30 * 60_000 };
  for (let i = 0; i < argv.length; i += 1) {
    const flag = argv[i];
    const next = () => argv[++i];
    if (flag === "--ledger") args.ledger = next();
    else if (flag === "--owner") args.owner = Number(next());
    else if (flag === "--out") args.out = next();
    else if (flag === "--poll-ms") args.pollMs = Number(next());
    else if (flag === "--settle-ms") args.settleMs = Number(next());
    else if (flag === "--recheck-ms") args.recheckMs = Number(next());
    else if (flag === "--verify-ms") args.verifyMs = Number(next());
    else if (flag === "--request-ms") args.requestMs = Number(next());
    else if (flag === "--max-life-ms") args.maxLifeMs = Number(next());
    else throw new Error(`unknown argument ${flag}`);
  }
  if (!args.ledger || !Number.isInteger(args.owner) || args.owner <= 0 || !args.out) throw new Error("--ledger, --owner and --out are required");
  return args;
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function run(args) {
  const ledger = new LedLedger(args.ledger);
  const receipt = { pid: process.pid, owner: args.owner, started: new Date().toISOString(), cleared: [], problems: [] };
  const started = monoNow();
  // Per lease (keyed by target): when it was last cleared and verified off.
  const handled = new Map();
  let ownerGoneAt = null;
  const beat = () => {
    try {
      writeDurable(ledger.watchdogFile, JSON.stringify({ pid: process.pid, ownerPid: args.owner, bootId: bootId(), heartbeatMono: monoNow(), heartbeatAt: new Date().toISOString() }));
    } catch (error) {
      receipt.problems.push(`heartbeat: ${error.code || error.message}`);
    }
  };
  const save = (extra = {}) => {
    try {
      fs.mkdirSync(args.out, { recursive: true, mode: 0o700 });
      fs.writeFileSync(path.join(args.out, "led-watchdog.json"), JSON.stringify({ ...receipt, ownerGoneMs: ownerGoneAt === null ? null : ownerGoneAt - started, ...extra, at: new Date().toISOString() }, null, 1));
    } catch {
      // the exit status still carries the result
    }
  };
  const verifyOptions = {
    attempts: DEFAULT_CLEAR_ATTEMPTS,
    verifyMs: args.verifyMs,
    pollMs: Math.min(3000, Math.max(100, Math.floor(args.verifyMs / 10))),
    requestMs: args.requestMs,
  };
  const clearBudgetMs = clearOperationBudgetMs(verifyOptions);
  const clearingTimeoutMs = Math.max(2000, args.requestMs + args.verifyMs + 3000);
  const clearingMaxSpanMs = Math.max(clearingTimeoutMs, clearBudgetMs + 3000);
  const otherActorActive = (liveEntry, { mono, wall, currentBootId }) => {
    const holder = activeClearingOwner(liveEntry, {
      mono,
      wall,
      maxAgeMs: clearingTimeoutMs,
      maxSpanMs: clearingMaxSpanMs,
      currentBootId,
    });
    return Boolean(holder && holder !== "watchdog" && (holder !== "supervisor" || pidAlive(liveEntry.ownerPid)));
  };
  const claimClearing = (entry, claimBootId, { readStartedMono = null } = {}) => {
    let claimedStartedMono = null;
    const updated = ledger.update({ ...targetOf(entry), requestId: entry.requestId }, (liveEntry) => {
      const nowMono = monoNow();
      const nowWall = Date.now();
      const nowIso = new Date(nowWall).toISOString();
      if (otherActorActive(liveEntry, { mono: nowMono, wall: nowWall, currentBootId: claimBootId })) {
        return null;
      }
      if (
        Number.isFinite(readStartedMono) &&
        Number.isFinite(liveEntry.supervisorClearedMono) &&
        (liveEntry.supervisorClearedBootId ?? liveEntry.bootId ?? null) === claimBootId &&
        (liveEntry.supervisorClearedRequestId || null) === (liveEntry.requestId || null) &&
        liveEntry.supervisorClearedMono >= readStartedMono
      ) {
        return null;
      }
      claimedStartedMono = nowMono;
      return {
        clearingOwner: "watchdog",
        clearingAt: nowIso,
        clearingMono: nowMono,
        clearingStartedMono: nowMono,
        clearingBootId: claimBootId,
        clearingRequestId: liveEntry.requestId,
        watchdogClearingAt: nowIso,
        watchdogClearingMono: nowMono,
        watchdogClearingStartedMono: nowMono,
        watchdogClearingBootId: claimBootId,
        watchdogClearingRequestId: liveEntry.requestId,
        watchdogClearedAt: null,
        watchdogClearedMono: null,
        watchdogClearedBootId: null,
        watchdogClearedRequestId: null,
        watchdogRecheckedAt: null,
        watchdogRecheckedMono: null,
        watchdogRecheckedBootId: null,
        watchdogRecheckedRequestId: null,
      };
    });
    return updated > 0 ? claimedStartedMono : null;
  };
  const refreshClearing = (entry, startedMono, claimBootId) => {
    try {
      ledger.update({ ...targetOf(entry), requestId: entry.requestId }, (liveEntry) => {
        const nowMono = monoNow();
        if (nowMono - startedMono >= clearBudgetMs) return null;
        if (
          liveEntry.clearingOwner !== "watchdog" ||
          liveEntry.clearingStartedMono !== startedMono ||
          (liveEntry.clearingBootId ?? null) !== claimBootId
        ) {
          return null;
        }
        const nowIso = new Date().toISOString();
        return {
          clearingAt: nowIso,
          clearingMono: nowMono,
          watchdogClearingAt: nowIso,
          watchdogClearingMono: nowMono,
        };
      });
    } catch {
      // the clear continues; supervisor bounds stale stamps
    }
  };
  const markClearFinished = (entry, startedMono, claimBootId, verified) => {
    try {
      ledger.update({ ...targetOf(entry), requestId: entry.requestId }, (liveEntry) => {
        const ownsClaim =
          liveEntry.clearingOwner === "watchdog" &&
          liveEntry.clearingStartedMono === startedMono &&
          (liveEntry.clearingBootId ?? null) === claimBootId;
        if (!ownsClaim) return null;
        const nowIso = verified ? new Date().toISOString() : null;
        const nowMono = verified ? monoNow() : null;
        const currentBootId = verified ? bootId() : null;
        return {
          ...EMPTY_CLEARING_CLAIM,
          ...EMPTY_WATCHDOG_CLEARING,
          watchdogClearedAt: nowIso,
          watchdogClearedMono: nowMono,
          watchdogClearedBootId: currentBootId,
          watchdogClearedRequestId: verified ? liveEntry.requestId : null,
          watchdogRecheckedAt: nowIso,
          watchdogRecheckedMono: nowMono,
          watchdogRecheckedBootId: currentBootId,
          watchdogRecheckedRequestId: verified ? liveEntry.requestId : null,
        };
      });
    } catch {
      // the ledger is re-read on the next poll
    }
  };
  const markRechecked = (entry) => {
    try {
      const currentBootId = bootId();
      ledger.update({ ...targetOf(entry), requestId: entry.requestId }, (liveEntry) => {
        const nowMono = monoNow();
        const nowWall = Date.now();
        if (otherActorActive(liveEntry, { mono: nowMono, wall: nowWall, currentBootId })) {
          return null;
        }
        return {
          watchdogRecheckedAt: new Date(nowWall).toISOString(),
          watchdogRecheckedMono: nowMono,
          watchdogRecheckedBootId: currentBootId,
          watchdogRecheckedRequestId: liveEntry.requestId,
        };
      });
    } catch {
      // the ledger is re-read on the next poll
    }
  };
  const runTrackedClear = async (entry, options = {}) => {
    // Atomically verify under the ledger lock that this lease request is still
    // armed and unclaimed by the supervisor, claim bounded clearing ownership,
    // refresh while active up to the clear budget, and release in finally.
    const claimBootId = bootId();
    let startedMono = null;
    try {
      startedMono = claimClearing(entry, claimBootId, options);
    } catch (error) {
      receipt.problems.push(`claim: ${String(error && error.message ? error.message : error).slice(0, 120)}`);
      return null;
    }
    if (!Number.isFinite(startedMono)) return null;
    let active = true;
    const refreshMs = Math.max(50, Math.min(args.pollMs, 1000));
    const refreshTimer = setInterval(() => {
      if (!active) return;
      if (monoNow() - startedMono >= clearBudgetMs) return;
      refreshClearing(entry, startedMono, claimBootId);
    }, refreshMs);
    let outcome = null;
    try {
      outcome = await clearAndVerify(entry, verifyOptions);
    } finally {
      active = false;
      clearInterval(refreshTimer);
      markClearFinished(entry, startedMono, claimBootId, Boolean(outcome && outcome.verified));
    }
    return outcome;
  };
  // The heartbeat runs on its own timer, so a long out-of-band CLEAR never
  // makes the watchdog look dead to the crawler.
  beat();
  const heartbeat = setInterval(beat, Math.max(50, args.pollMs));
  try {
    return await loop();
  } finally {
    clearInterval(heartbeat);
  }

  async function loop() {
    for (;;) {
      const now = monoNow();
      const ownerAlive = pidAlive(args.owner);
      if (!ownerAlive && ownerGoneAt === null) ownerGoneAt = now;
      let entries = [];
      try {
        entries = ledger.entries();
      } catch (error) {
        receipt.problems.push(`ledger unreadable: ${String(error.message).slice(0, 120)}`);
      }
      // Leases of this owner, and any lease whose owner is dead (an earlier run).
      const mine = entries.filter((entry) => entry.ownerPid === args.owner || !pidAlive(entry.ownerPid));
      for (const entry of mine) {
        const key = keyOf(entry);
        const expired = leaseExpired(entry, { mono: now });
        const ownerGone = entry.ownerPid === args.owner ? !ownerAlive : true;
        const previous = handled.get(key);
        const last = previous?.requestId === entry.requestId && previous?.pending === entry.pending ? previous : null;
        const generation = { requestId: entry.requestId, pending: entry.pending };
        if (!expired && !ownerGone) continue;
        const reason = ownerGone ? "owner-gone" : "lease-expired";
        if (!last?.verified) {
          const outcome = await runTrackedClear(entry);
          if (!outcome) continue;
          handled.set(key, { ...generation, at: monoNow(), verified: outcome.verified });
          receipt.cleared.push({ slot: entry.slot, system_id: entry.system_id, enclosure_id: entry.enclosure_id, reason, verified: outcome.verified, detail: outcome.detail, at: new Date().toISOString() });
          save();
          continue;
        }
        // Already cleared once: re-check periodically; a late IDENTIFY is cleared again.
        if (monoNow() - last.at < (ownerGone ? Math.min(args.recheckMs, args.settleMs) : args.recheckMs)) continue;
        const readAt = monoNow();
        const read = await readIdentify(entry, { requestMs: args.requestMs });
        if (read.off !== true) {
          const outcome = await runTrackedClear(entry, { readStartedMono: readAt });
          if (!outcome) continue;
          handled.set(key, { ...generation, at: monoNow(), verified: outcome.verified, settledFrom: outcome.verified ? monoNow() : null });
          receipt.cleared.push({ slot: entry.slot, system_id: entry.system_id, enclosure_id: entry.enclosure_id, reason: `${reason}-again`, verified: outcome.verified, detail: outcome.detail, at: new Date().toISOString() });
          save();
          continue;
        }
        handled.set(key, { ...last, at: monoNow(), verified: true, settledFrom: last.settledFrom || last.at });
        // With the owner gone, a lease that stayed off for the settle period is done.
        if (ownerGone && acknowledged(entry) && readAt - (last.settledFrom || last.at) >= args.settleMs) {
          ledger.disarm(entry);
          handled.delete(key);
        } else {
          markRechecked(entry);
        }
      }
      if (!ownerAlive) {
        let left = [];
        try {
          left = ledger.entries().filter((entry) => entry.ownerPid === args.owner || !pidAlive(entry.ownerPid));
        } catch {
          left = [{}];
        }
        if (!left.length) {
          save({ ok: receipt.cleared.every((item) => item.verified || receipt.cleared.some((later) => later.slot === item.slot && later.verified)), remaining: 0, finished: new Date().toISOString() });
          return 0;
        }
        if (monoNow() - ownerGoneAt >= args.maxLifeMs) {
          save({ ok: false, remaining: left.length, error: "watchdog recovery deadline; reconcile remaining leases", finished: new Date().toISOString() });
          return 3;
        }
      }
      await sleep(args.pollMs);
    }
  }
}

if (require.main === module) {
  let args;
  try {
    args = parseArgs(process.argv.slice(2));
  } catch (error) {
    process.stderr.write(`${error.message}\n`);
    process.exit(2);
  }
  // Never stopped by the crawler's terminal or process group.
  for (const signal of ["SIGHUP", "SIGINT"]) process.on(signal, () => {});
  run(args).then((code) => process.exit(code), (error) => {
    process.stderr.write(`led watchdog failed: ${String(error && error.message ? error.message : error).slice(0, 200)}\n`);
    process.exit(3);
  });
}

module.exports = { parseArgs, run };
