// Shared write-policy, busy-read retry, and SMART summary settlement helpers
// used by both the main page (app.js) and Storage Fabric (sas_fabric_view.js).
(function (root) {
  "use strict";
  const BUSY_READ_RETRY_LIMIT = 3;
  const BUSY_READ_RETRY_MAX_DELAY_MS = 10000;
  const SMART_SUMMARY_REQUEST_TIMEOUT_MS = 15000;
  const SMART_HEALTH_WINDOW_MS = 3600000;
  const PLACEHOLDER_HEALTH_WORDS = new Set(["unknown", "unknown!", "n/a", "none", "not read", "not reported", "unavailable"]);

  function normalizeWritePolicy(raw) {
    if (!raw || typeof raw !== "object") {
      return { enabled: true, mode: "", reason: "", publicOrigin: "" };
    }
    const publicOrigin = typeof raw.publicOrigin === "string"
      ? raw.publicOrigin
      : (typeof raw.public_origin === "string" ? raw.public_origin : "");
    return {
      enabled: raw.enabled !== false,
      mode: typeof raw.mode === "string" ? raw.mode : "",
      reason: typeof raw.reason === "string" ? raw.reason : "",
      publicOrigin,
    };
  }

  function describeWriteRejection(error, writePolicy) {
    const originRefusals = [
      "Cross-origin Main UI mutation rejected.",
      "Main UI authorization mode is unavailable.",
      "Cross-origin Read UI mutation rejected.",
      "Read UI authorization mode is unavailable.",
    ];
    const detail = typeof error?.detail === "string" ? error.detail : "";
    if (!originRefusals.includes(detail)) {
      return detail || error?.message || `Request failed with ${Number(error?.status) || 403}`;
    }
    const origin = writePolicy?.publicOrigin || "";
    return origin
      ? `This server does not allow changes from this address. Open the UI at ${origin}.`
      : "This server does not allow changes from this address.";
  }

  function busyReadRetryDelayMs(error, maxDelayMs) {
    const cap = maxDelayMs ?? (typeof BUSY_READ_RETRY_MAX_DELAY_MS === "number" ? BUSY_READ_RETRY_MAX_DELAY_MS : 10000);
    if (error?.status !== 503 || !Number.isFinite(error?.retryAfterSeconds)) return null;
    return Math.min(Math.max(error.retryAfterSeconds * 1000, 1000), cap);
  }

  function busyReadRetryMessage(attempt, delayMs, limit = BUSY_READ_RETRY_LIMIT) {
    return `The inventory is still refreshing. Trying again in ${Math.round(delayMs / 1000)} s (retry ${attempt} of ${limit}).`;
  }

  function waitMs(delayMs) {
    return new Promise((resolve) => (typeof window !== "undefined" ? window.setTimeout : setTimeout)(resolve, delayMs));
  }

  async function retryBusyRead(read, options = {}) {
    const isCurrent = options.isCurrent || (() => true);
    const onRetry = options.onRetry || null;
    const wait = options.wait || waitMs;
    const limit = options.limit || BUSY_READ_RETRY_LIMIT;
    const maxDelayMs = options.maxDelayMs || BUSY_READ_RETRY_MAX_DELAY_MS;
    for (let attempt = 1; ; attempt += 1) {
      try {
        return await read();
      } catch (error) {
        const delayMs = busyReadRetryDelayMs(error, maxDelayMs);
        if (delayMs === null || attempt > limit || !isCurrent()) throw error;
        if (onRetry) onRetry(attempt, delayMs, error);
        await wait(delayMs);
        if (!isCurrent()) throw error;
      }
    }
  }

  function isSmartSummaryTimeout(error) {
    return error?.name === "TimeoutError";
  }

  function smartSummaryFailureMessage(error, timeoutMs = SMART_SUMMARY_REQUEST_TIMEOUT_MS) {
    if (isSmartSummaryTimeout(error)) {
      return `SMART did not answer within ${Math.round(timeoutMs / 1000)} s, so its details are unavailable.`;
    }
    return error?.message || String(error);
  }

  function formatSmartHealthText(summary) {
    const status = summary?.smart_health_status;
    const words = summary?.smart_health_words;
    if (!status) return "";
    if (!["FAILED", "PASSED", "PASS", "OK", "HEALTHY", "N/A"].includes(String(status).trim().toUpperCase())) {
      return `no clear result (${status})`;
    }
    return words && words !== "FAILED!" ? `${status} (${words})` : words || status;
  }

  // A complete SMART answer replaces a prior reading; a partial answer without
  // health replaces all fresh measurements while keeping only the older health
  // and its own timestamp (#1950, #1999).
  function settleSmartSummaryEntry(owner, data, error = null, options = {}) {
    const now = options.now ?? Date.now();
    const timeoutMs = options.timeoutMs ?? (typeof SMART_SUMMARY_REQUEST_TIMEOUT_MS === "number" ? SMART_SUMMARY_REQUEST_TIMEOUT_MS : 15000);
    const maxDelayMs = options.maxDelayMs ?? (typeof BUSY_READ_RETRY_MAX_DELAY_MS === "number" ? BUSY_READ_RETRY_MAX_DELAY_MS : 10000);
    const emptyMessage = options.emptyMessage ?? "SMART detail returned an empty payload.";
    const prevData = owner?.data && owner.data.available !== false ? owner.data : null;
    const prevHealthReadAt = owner?.healthReadAt ?? owner?.readAt;
    const parsedDataReadAt = data?.read_at ? Date.parse(data.read_at) : Number.NaN;
    const dataReadAt = Number.isFinite(parsedDataReadAt) ? parsedDataReadAt : now;
    let failure = null;
    let partialHealth = false;
    if (error) {
      failure = smartSummaryFailureMessage(error, timeoutMs);
    } else if (!data) {
      failure = emptyMessage;
    } else if (data.available === false) {
      failure = data.message || "SMART detail is unavailable for this disk.";
    } else if (prevData) {
      const prevHealth = String(prevData.smart_health_status || "").trim().toUpperCase();
      if (prevHealth && prevHealth !== "N/A") {
        const unread = Array.isArray(data.unread_fields) ? data.unread_fields : [];
        const nextHealth = String(data.smart_health_status || "").trim().toUpperCase();
        if (unread.includes("smart_health_status") || !nextHealth || nextHealth === "N/A") {
          failure = data.message || "SMART returned a partial reading without health status.";
          partialHealth = true;
        } else if (prevHealth === "FAILED" && !["FAILED", "PASSED", "PASS", "OK", "HEALTHY"].includes(nextHealth)) {
          failure = data.message || `SMART returned an unclear health result (${data.smart_health_status}).`;
          partialHealth = true;
        }
      }
    }
    const busyDelay = busyReadRetryDelayMs(error, maxDelayMs);
    const kept = Boolean(failure && prevData);
    const validNew = !failure && data && data.available !== false;
    let nextData = validNew ? data : (prevData || (data && data.available === false ? data : { available: false, message: failure }));
    if (partialHealth && prevData && data) {
      const unread = Array.isArray(data.unread_fields) ? data.unread_fields.filter((f) => f !== "smart_health_status") : [];
      nextData = {
        ...data,
        smart_health_status: prevData.smart_health_status,
        ...(prevData.smart_health_words ? { smart_health_words: prevData.smart_health_words } : {}),
        unread_fields: unread,
      };
    }
    return {
      loading: false,
      refreshing: false,
      data: nextData,
      readAt: (validNew || partialHealth) ? dataReadAt : (prevData ? owner.readAt : undefined),
      ...(partialHealth && prevHealthReadAt !== undefined ? { healthReadAt: prevHealthReadAt }
        : (!validNew && prevData && owner?.healthReadAt !== undefined ? { healthReadAt: owner.healthReadAt } : {})),
      requestedAt: now,
      ...(owner && "generation" in owner ? { generation: owner.generation } : {}),
      ...(kept ? { keptAfter: failure } : {}),
      ...(isSmartSummaryTimeout(error) ? { timedOut: true, timeoutMs } : {}),
      ...(busyDelay === null ? {}
        : { transient: true, retryNotBefore: now + Math.max(1000, error.retryAfterSeconds * 1000) }),
    };
  }

  function smartKeptReadingNote(entry, formatTime, defaultTimeoutMs = SMART_SUMMARY_REQUEST_TIMEOUT_MS) {
    if (!entry?.keptAfter || entry.data?.available === false) return null;
    const ts = entry.healthReadAt ?? entry.readAt;
    const lastReading = ts
      ? `the reading from ${formatTime(new Date(ts).toISOString())}`
      : "the last reading";
    if (entry.timedOut) {
      return `SMART did not answer within ${Math.round((entry.timeoutMs ?? defaultTimeoutMs) / 1000)} s; showing ${lastReading}.`;
    }
    return `SMART was not read again: ${String(entry.keptAfter).replace(/[.\s]*$/, "")}. Showing ${lastReading}.`;
  }

  function encodeBasicAuthorization(username, password) {
    const bytes = new TextEncoder().encode(`${username}:${password}`);
    let binary = "";
    bytes.forEach((byte) => {
      binary += String.fromCharCode(byte);
    });
    return `Basic ${btoa(binary)}`;
  }

  function applyWriteRejection(error, writePolicy, onUnauthorized) {
    const status = Number(error?.status);
    if (status !== 401 && status !== 403) return { handled: false };
    if (status === 401) {
      onUnauthorized?.();
      const reason = typeof error?.detail === "string" && error.detail
        ? error.detail
        : error?.message || `Request failed with ${status}`;
      return {
        handled: true,
        policy: {
          enabled: false,
          mode: writePolicy?.mode || "",
          publicOrigin: writePolicy?.publicOrigin || "",
          reason,
        },
        message: reason,
      };
    }
    // A 403 refuses one request. Controls stay usable; the next refresh re-syncs policy (#460, #1950).
    error.message = describeWriteRejection(error, writePolicy);
    return { handled: true, policy: null, message: error.message };
  }

  function resolveSnapshotWritePolicy(snapshot, writeAuthorization) {
    const raw = snapshot?.write_policy;
    if (!raw || typeof raw !== "object") return null;
    const policy = normalizeWritePolicy(raw);
    if (policy.mode === "basic" && writeAuthorization) {
      policy.enabled = true;
      policy.reason = "";
    }
    return policy;
  }

  function smartSummaryEntryNeedsRead(entry, ttlMs = 300000, now = Date.now()) {
    if (!entry) return true;
    if (entry.loading || entry.refreshing) return false;
    if (entry.transient) return now >= (entry.retryNotBefore || 0);
    const requestedAt = Number(entry.requestedAt) || 0;
    return requestedAt <= 0 || now - requestedAt >= ttlMs;
  }

  function startSmartSummaryRead(previous, generation) {
    const prevData = previous?.transient && !previous.readAt
      ? null
      : (previous?.data?.available !== false ? previous?.data || null : null);
    return {
      loading: !prevData,
      refreshing: Boolean(prevData),
      data: prevData,
      readAt: prevData ? previous.readAt : undefined,
      ...(prevData && previous.healthReadAt !== undefined ? { healthReadAt: previous.healthReadAt } : {}),
      ...(prevData && previous.keptAfter ? { keptAfter: previous.keptAfter } : {}),
      ...(prevData && previous.timedOut ? { timedOut: previous.timedOut, timeoutMs: previous.timeoutMs } : {}),
      requestedAt: Date.now(),
      ...(generation !== undefined ? { generation } : {}),
    };
  }

  function buildAuthenticatedHeaders(url, headers, writePolicy, writeAuthorization, signInMessage = "Sign in to make changes.", pageLocation = null) {
    if (writePolicy?.mode === "network") return headers;
    if (!writeAuthorization) {
      const failure = new Error(signInMessage);
      failure.status = 401;
      throw failure;
    }
    const loc = pageLocation || (typeof window !== "undefined" ? window.location : null);
    const target = new URL(url, loc.href);
    if (target.origin !== loc.origin) {
      const failure = new Error("Write credentials can only be sent to a same-origin endpoint.");
      failure.status = 403;
      throw failure;
    }
    return { ...headers, Authorization: writeAuthorization };
  }

  function formatSmartSummaryLine(summary, entry, helpers = {}) {
    const { formatPowerOn, powerOnNotRead, formatTime } = helpers;
    if (!summary) return entry?.retryNote || "";
    if (summary.available === false) return entry?.retryNote || summary.message || "SMART unavailable";
    const unread = Array.isArray(summary.unread_fields) ? summary.unread_fields : [];
    const notRead = (field) => unread.includes(field);
    const base = [
      formatSmartHealthText(summary) || (notRead("smart_health_status") ? "health not read" : null),
      summary.temperature_c != null ? `${summary.temperature_c} C` : (notRead("temperature_c") ? "temperature not read" : null),
      formatPowerOn?.(summary) || (powerOnNotRead?.(summary) ? "power on not read" : null),
    ].filter(Boolean).join(" / ");
    if (!entry?.keptAfter) return base;
    const ts = entry.healthReadAt ?? entry.readAt;
    const when = ts && formatTime ? `from ${formatTime(new Date(ts).toISOString())}` : "older";
    return base ? `${base} (older reading ${when})` : `older reading ${when}`;
  }

  function isSmartEntryFailed(smartEntry, slot = null) {
    const data = smartEntry?.data;
    return String(data?.smart_health_status || "").trim().toUpperCase() === "FAILED"
      || Number(data?.predictive_errors) > 0
      || (!smartEntry && slot?.smart_health?.result === "failed");
  }

  function isSlotHealthNotReported(slot, occupancy) {
    return Boolean(slot && !slot.health && occupancy === "present" && (slot.non_identify_state || slot.state) === "unknown");
  }

  function effectiveSmartHealth(slot, smartEntry, now = Date.now()) {
    const sh = slot?.smart_health;
    const serverReadAt = sh?.read_at ? (Date.parse(sh.read_at) || 0) : 0;
    const serverFact = sh?.result ? { result: sh.result, words: sh.words || null, readAt: serverReadAt, current: Boolean(sh.current) } : null;
    if (!smartEntry || smartEntry.loading) return serverFact;
    const data = smartEntry.data;
    const status = String(data?.smart_health_status || "").trim().toUpperCase();
    const predictiveFailed = Number(data?.predictive_errors) > 0;
    const entryReadAt = Number(predictiveFailed ? smartEntry.readAt : (smartEntry.healthReadAt ?? smartEntry.readAt)) || 0;
    const entryResult = data && data.available !== false
      ? ((status === "FAILED" || predictiveFailed) ? "failed" : ["PASSED", "PASS", "OK", "HEALTHY"].includes(status) ? "healthy" : null)
      : null;
    const badAttempt = Boolean(smartEntry.keptAfter || smartEntry.transient || data?.available === false || data?.unavailable_since || data?.unavailable_reason || !entryResult);
    const words = predictiveFailed && status !== "FAILED" ? "predicted failure" : (data?.smart_health_words || data?.smart_health_status || null);
    if (serverFact) {
      if (entryResult && (predictiveFailed || !badAttempt) && entryReadAt > serverReadAt) {
        return { result: entryResult, words, readAt: entryReadAt, current: entryResult === "failed" || (!badAttempt && now - entryReadAt <= SMART_HEALTH_WINDOW_MS) };
      }
      return serverFact.result === "healthy" && badAttempt && (Number(smartEntry.requestedAt) || 0) > serverReadAt ? { ...serverFact, current: false } : serverFact;
    }
    return entryResult ? { result: entryResult, words, readAt: entryReadAt, current: entryResult === "failed" || (!badAttempt && (!entryReadAt || now - entryReadAt <= SMART_HEALTH_WINDOW_MS)) } : null;
  }

  function displaySlotState(slot, smartEntry, occupancy, { fallbackLabel = "", isViewSlot = false, now = Date.now() } = {}) {
    const smartFact = occupancy === "present" ? effectiveSmartHealth(slot, smartEntry, now) : null;
    const rawNonId = slot?.non_identify_state && slot.non_identify_state !== "identify" ? slot.non_identify_state : null;
    const serverBase = rawNonId || (slot?.state === "matched" ? "healthy" : slot?.state) || "unknown";
    let base = serverBase;
    const healthWord = String(slot?.health || "").trim();
    const placeholder = !healthWord || PLACEHOLDER_HEALTH_WORDS.has(healthWord.toLowerCase());
    const raw = slot?.raw_status;
    const sesBad = Boolean(raw && (raw.ses_disabled || raw.ses_fault_requested || raw.ses_predicted_failure || (raw.ses_fault_sensed && !/^non[-\s]?critical$/i.test(String(raw.status || "").trim()))));
    const sesGood = Boolean(raw && typeof raw.status === "string" && /^(ok|good|healthy|normal|online|optimal)\b/i.test(raw.status.trim()) && !sesBad);
    if (occupancy === "present") {
      if (smartFact?.result === "failed") base = "fault";
      else if (serverBase === "fault" && slot?.smart_health?.result === "failed" && smartFact?.result === "healthy" && smartFact.current && !sesBad) base = "healthy";
      else if (serverBase === "healthy" && placeholder && !sesGood && slot?.smart_health?.result === "healthy" && smartFact && !smartFact.current) base = "unknown";
      else if (serverBase === "unknown" && placeholder && !sesBad && smartFact?.result === "healthy" && smartFact.current) base = "healthy";
    }
    const smartFailed = smartFact?.result === "failed";
    const smartPassed = base === "healthy" && placeholder && !sesGood && smartFact?.result === "healthy" && smartFact.current;
    const notReported = occupancy === "present" && base === "unknown" && !healthWord;
    const visualState = slot?.identify_active ? "identify" : (isViewSlot && base === "healthy" && slot?.state === "matched" ? "matched" : base);
    const label = notReported ? "Health not reported" : smartFailed ? (healthWord ? "FAILED" : "SMART failed") : smartPassed ? "SMART passed" : (fallbackLabel || healthWord || base);
    return { base, visualState, tone: base, label, smartFailed, smartPassed, notReported, smartFact };
  }

  function formatSmartHealthFact(summary, slot, occupancy, smartEntry = null, faultText = null) {
    const display = displaySlotState(slot, smartEntry || (summary ? { data: summary } : null), occupancy);
    const unread = Array.isArray(summary?.unread_fields) ? summary.unread_fields : [];
    const health = display.base === "fault" && !display.smartFailed
      ? [slot?.health, faultText || "fault"].filter(Boolean).join(" / ")
      : formatSmartHealthText(summary) || (unread.includes("smart_health_status") ? "SMART health not read" : display.smartFailed ? "SMART failed" : display.smartPassed ? "SMART passed" : display.notReported ? "Health not reported" : slot?.health || slot?.state);
    const temperature = summary?.temperature_c != null ? `${summary.temperature_c} C` : unread.includes("temperature_c") ? "temperature not read" : slot?.temperature_c ? `${slot.temperature_c} C` : null;
    return [health, temperature].filter(Boolean).join(" / ");
  }

  const api = {
    BUSY_READ_RETRY_LIMIT, BUSY_READ_RETRY_MAX_DELAY_MS, SMART_SUMMARY_REQUEST_TIMEOUT_MS,
    normalizeWritePolicy, describeWriteRejection, encodeBasicAuthorization, buildAuthenticatedHeaders,
    applyWriteRejection, resolveSnapshotWritePolicy, busyReadRetryDelayMs, busyReadRetryMessage,
    waitMs, retryBusyRead, isSmartSummaryTimeout, smartSummaryFailureMessage,
    formatSmartHealthText, formatSmartHealthFact, formatSmartSummaryLine, smartSummaryEntryNeedsRead,
    startSmartSummaryRead, settleSmartSummaryEntry, smartKeptReadingNote,
    isSmartEntryFailed, isSlotHealthNotReported, effectiveSmartHealth, displaySlotState,
  };
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.TnjUiShared = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
