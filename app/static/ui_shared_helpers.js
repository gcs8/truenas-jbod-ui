// Shared write-policy, busy-read retry, and SMART summary settlement helpers
// used by both the main page (app.js) and Storage Fabric (sas_fabric_view.js).
(function (root) {
  "use strict";
  const BUSY_READ_RETRY_LIMIT = 3;
  const BUSY_READ_RETRY_MAX_DELAY_MS = 10000;
  const SMART_SUMMARY_REQUEST_TIMEOUT_MS = 15000;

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

  // Only a complete SMART answer replaces a prior reading (#1950, #1999). A
  // timeout, busy 503, refusal, unavailable payload, or partial reading without
  // health keeps the last reading with its original readAt; a known FAILED is
  // cleared only by a clear healthy reading (or updated by a newer FAILED).
  function settleSmartSummaryEntry(owner, data, error = null, options = {}) {
    const now = options.now ?? Date.now();
    const timeoutMs = options.timeoutMs ?? (typeof SMART_SUMMARY_REQUEST_TIMEOUT_MS === "number" ? SMART_SUMMARY_REQUEST_TIMEOUT_MS : 15000);
    const maxDelayMs = options.maxDelayMs ?? (typeof BUSY_READ_RETRY_MAX_DELAY_MS === "number" ? BUSY_READ_RETRY_MAX_DELAY_MS : 10000);
    const emptyMessage = options.emptyMessage ?? "SMART detail returned an empty payload.";
    const prevData = owner?.data && owner.data.available !== false ? owner.data : null;
    let failure = null;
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
        } else if (prevHealth === "FAILED" && !["FAILED", "PASSED", "PASS", "OK", "HEALTHY"].includes(nextHealth)) {
          failure = data.message || `SMART returned an unclear health result (${data.smart_health_status}).`;
        }
      }
    }
    const busyDelay = busyReadRetryDelayMs(error, maxDelayMs);
    const kept = Boolean(failure && prevData);
    const validNew = !failure && data && data.available !== false;
    return {
      loading: false,
      refreshing: false,
      data: validNew ? data : (prevData || (data && data.available === false ? data : { available: false, message: failure })),
      readAt: validNew ? now : (prevData ? owner.readAt : undefined),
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
    const lastReading = entry.readAt
      ? `the reading from ${formatTime(new Date(entry.readAt).toISOString())}`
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
    const when = entry.readAt && formatTime ? `from ${formatTime(new Date(entry.readAt).toISOString())}` : "older";
    return base ? `${base} (older reading ${when})` : `older reading ${when}`;
  }

  function isSmartEntryFailed(smartEntry) {
    return String(smartEntry?.data?.smart_health_status || "").trim().toUpperCase() === "FAILED";
  }

  function isSlotHealthNotReported(slot, occupancy) {
    return Boolean(slot && !slot.health && occupancy === "present" && (slot.non_identify_state || slot.state) === "unknown");
  }

  function syncSlotFromSmart(slot, smartEntry, occupancy, isViewSlot = false) {
    if (!slot || occupancy !== "present") return false;
    const prevBase = slot.non_identify_state || slot.state;
    const smartOwned = slot.health === "SMART passed" || slot.health === "SMART failed";
    if (!smartOwned && (prevBase !== "unknown" || slot.health)) return false;
    const data = smartEntry?.data;
    if (!data) return false;
    const raw = slot.raw_status;
    const sesBad = Boolean(raw && (raw.ses_disabled || raw.ses_fault_requested || raw.ses_fault_sensed || raw.ses_predicted_failure));
    let nextHealth = null, nextBase = "unknown";
    if (isSmartEntryFailed(smartEntry)) {
      nextHealth = "SMART failed";
      nextBase = "fault";
    } else if (!sesBad && data.available !== false && !data.unavailable_since && !data.unavailable_reason && !smartEntry.keptAfter && !smartEntry.transient
      && ["PASSED", "PASS", "OK", "HEALTHY"].includes(String(data.smart_health_status || "").trim().toUpperCase())) {
      nextHealth = "SMART passed";
      nextBase = "healthy";
    }
    const nextState = slot.identify_active ? "identify" : (isViewSlot && nextBase === "healthy" ? "matched" : nextBase);
    if ((slot.health ?? null) === nextHealth && prevBase === nextBase && slot.state === nextState) return false;
    slot.health = nextHealth;
    slot.non_identify_state = nextBase;
    slot.state = nextState;
    return true;
  }

  function slotHealthDisplay(slot, smartEntry, occupancy, fallbackLabel, fallbackTone = fallbackLabel) {
    if (isSlotHealthNotReported(slot, occupancy)) return { label: "Health not reported", tone: "unknown" };
    const base = slot?.non_identify_state || slot?.state;
    if (slot?.health === "SMART passed" && (base === "healthy" || base === "matched")) return { label: "SMART passed", tone: "healthy" };
    if (slot?.health === "SMART failed" && base === "fault") return { label: "SMART failed", tone: "failed" };
    if (isSmartEntryFailed(smartEntry)) return { label: "FAILED", tone: "failed" };
    return { label: fallbackLabel, tone: fallbackTone };
  }

  function formatSmartHealthFact(summary, slot, occupancy) {
    const unread = Array.isArray(summary?.unread_fields) ? summary.unread_fields : [];
    const health = formatSmartHealthText(summary)
      || (unread.includes("smart_health_status") ? "SMART health not read"
        : isSlotHealthNotReported(slot, occupancy) ? "Health not reported" : slot?.health || slot?.state);
    const temperature = summary?.temperature_c != null ? `${summary.temperature_c} C`
      : unread.includes("temperature_c") ? "temperature not read"
        : slot?.temperature_c ? `${slot.temperature_c} C` : null;
    return [health, temperature].filter(Boolean).join(" / ");
  }

  const api = {
    BUSY_READ_RETRY_LIMIT, BUSY_READ_RETRY_MAX_DELAY_MS, SMART_SUMMARY_REQUEST_TIMEOUT_MS,
    normalizeWritePolicy, describeWriteRejection, encodeBasicAuthorization, buildAuthenticatedHeaders,
    applyWriteRejection, resolveSnapshotWritePolicy, busyReadRetryDelayMs, busyReadRetryMessage,
    waitMs, retryBusyRead, isSmartSummaryTimeout, smartSummaryFailureMessage,
    formatSmartHealthText, formatSmartHealthFact, formatSmartSummaryLine, smartSummaryEntryNeedsRead,
    startSmartSummaryRead, settleSmartSummaryEntry, smartKeptReadingNote,
    isSmartEntryFailed, isSlotHealthNotReported, syncSlotFromSmart, slotHealthDisplay,
  };
  if (typeof module === "object" && module.exports) module.exports = api;
  else root.TnjUiShared = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
