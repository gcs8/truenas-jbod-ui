"use strict";

(() => {
  const status = document.getElementById("history-refresh-status");
  const fastButton = document.getElementById("history-refresh-fast");
  const fullButton = document.getElementById("history-refresh-full");
  const collectorBanner = document.getElementById("collector-activity-banner");
  const buttons = [fastButton, fullButton].filter(Boolean);

  function readInitialOverview() {
    const bootstrap = document.getElementById("history-dashboard-bootstrap");
    if (!bootstrap) {
      return null;
    }
    return JSON.parse(bootstrap.textContent || "null");
  }

  function formatDuration(totalSeconds) {
    const seconds = Math.max(0, Number(totalSeconds || 0));
    const minutes = Math.floor(seconds / 60);
    const remainder = Math.floor(seconds % 60);
    if (minutes <= 0) {
      return `${remainder}s`;
    }
    return `${minutes}m ${remainder}s`;
  }

  function formatCount(value) {
    if (value === null || value === undefined) {
      return "-";
    }
    return `${value}`;
  }

  // The same markup as the count() macro in dashboard.html. The label sits on
  // its own span: a <dd> or a table cell may not take the role a label needs.
  function missingCount() {
    const mark = document.createElement("span");
    mark.setAttribute("role", "img");
    mark.setAttribute("title", "not counted yet");
    mark.setAttribute("aria-label", "not counted yet");
    mark.textContent = "-";
    return mark;
  }

  function setCount(id, value, suffix = "") {
    const element = document.getElementById(id);
    if (!element) return;
    if (value === null || value === undefined) {
      element.replaceChildren(missingCount(), suffix);
    } else {
      element.textContent = `${formatCount(value)}${suffix}`;
    }
  }

  function formatTimestamp(value, fallback = "never") {
    if (value === null || value === undefined || value === "") return fallback;
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "not recorded" : date.toLocaleString();
  }

  function formatBytes(value) {
    let size = Math.max(0, Number(value || 0));
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let unit = units[0];
    for (const candidate of units) {
      unit = candidate;
      if (size < 1024 || candidate === units[units.length - 1]) {
        break;
      }
      size /= 1024;
    }
    return unit === "B" ? `${Math.trunc(size)} B` : `${size.toFixed(1)} ${unit}`;
  }

  // #833: a size the service could not read is unknown, never an empty database.
  function databaseSizeLabel(value) {
    return typeof value === "number" && Number.isFinite(value) ? formatBytes(value) : "unknown";
  }

  function setText(id, value) {
    const element = document.getElementById(id);
    if (element) {
      element.textContent = value;
    }
  }

  function setError(id, value) {
    setText(id, statusValue(value, "none"));
    document.getElementById(id)?.classList?.toggle("status-error", Boolean(value));
  }

  function statusValue(value, fallback = "never") {
    return value === null || value === undefined || value === "" ? fallback : String(value);
  }

  // Missing or malformed evidence is "not recorded", never "none".
  function skippedScopesLabel(scopes) {
    if (!Array.isArray(scopes)) return "not recorded";
    if (!scopes.length) return "none";
    const parts = [];
    for (const scope of scopes) {
      if (!scope || typeof scope.system_id !== "string" || typeof scope.detail !== "string") return "not recorded";
      const name = scope.system_label || scope.system_id;
      const enclosure = scope.enclosure_label || scope.enclosure_id;
      parts.push(enclosure ? `${name} / ${enclosure}: ${scope.detail}` : `${name}: ${scope.detail}`);
    }
    return parts.join(" ");
  }

  // #2063: a failed disk that was not read again keeps its result, with the date.
  function failedDisksLabel(collector) {
    const count = collector.last_smart_failure_evidence_disks;
    if (count === null) return "not read";
    if (!Number.isInteger(count)) return "not recorded";
    if (count === 0) return collector.last_smart_failure_evidence_at ? "none" : "not read";
    const old = collector.last_smart_failure_unread_disks;
    if (!Number.isInteger(old) || old < 1) return String(count);
    const date = new Date(collector.last_smart_failure_unread_at ?? "");
    const readAt = Number.isNaN(date.getTime()) ? "an unknown time" : date.toLocaleString();
    const total = old === count ? "" : `${count} in total. `;
    return old === 1
      ? `${total}1 failed disk has not been read again. This view keeps the result read at ${readAt}.`
      : `${total}${old} failed disks have not been read again. This view keeps the results, the oldest read at ${readAt}.`;
  }

  function collectionInventoryLabel(value) {
    if (value === true) {
      return "fresh inventory";
    }
    if (value === false) {
      return "cached inventory";
    }
    return "not recorded";
  }

  function collectionDurationLabel(value) {
    return value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value)) ? `${Number(value).toFixed(1)}s` : "not recorded";
  }

  function backoffLabel(seconds) {
    const remaining = Number(seconds || 0);
    return remaining > 0 ? `${Math.ceil(remaining)}s remaining` : "inactive";
  }

  function collectorStateLabel(collector) {
    if (!collector.collector_running) return "Stopped";
    return collector.collector_starting ? "Starting" : "Running";
  }

  // Only the Full button waits out the cooldown; Quick refresh stays usable.
  const FULL_REFRESH_LABEL = fullButton ? fullButton.textContent : "Full refresh";
  let fullCooldownUntil = 0;
  let fullCooldownTimer = null;

  function fullRefreshLabel(secondsRemaining) {
    const remaining = Math.ceil(Number(secondsRemaining) || 0);
    if (remaining <= 0) return FULL_REFRESH_LABEL;
    return `${FULL_REFRESH_LABEL} (in ${formatDuration(remaining)})`;
  }

  function renderFullRefreshCooldown() {
    if (!fullButton) return;
    const remaining = Math.max(0, Math.ceil((fullCooldownUntil - Date.now()) / 1000));
    if (remaining <= 0 && fullCooldownTimer !== null) {
      clearInterval(fullCooldownTimer);
      fullCooldownTimer = null;
    }
    if (typeof document !== "undefined" && document.hidden && remaining > 0) {
      return;
    }
    const nextLabel = fullRefreshLabel(remaining);
    if (fullButton.textContent !== nextLabel) {
      fullButton.textContent = nextLabel;
    }
    const nextDisabled = refreshRunning || refreshUnknown || remaining > 0;
    if (fullButton.disabled !== nextDisabled) {
      fullButton.disabled = nextDisabled;
    }
  }

  // A 429 names the wait directly. An admitted full refresh that then failed
  // (500) has already started the cooldown, and its failure envelope carries the
  // current refresh state, so the Full button must stay held after it too.
  function refreshCooldownFromFailure(statusCode, payload) {
    if (statusCode === 429 && Number.isFinite(Number(payload?.retry_after_seconds))) {
      return Number(payload.retry_after_seconds);
    }
    const remaining = payload?.refresh?.full_refresh_cooldown_seconds_remaining;
    if (remaining !== null && remaining !== undefined && Number.isFinite(Number(remaining))) {
      return Number(remaining);
    }
    return undefined;
  }

  function updateFullRefreshCooldown(secondsRemaining) {
    const remaining = Number(secondsRemaining);
    if (!Number.isFinite(remaining)) return;
    fullCooldownUntil = Date.now() + Math.max(0, remaining) * 1000;
    if (remaining > 0 && fullCooldownTimer === null) {
      fullCooldownTimer = setInterval(renderFullRefreshCooldown, 1000);
    }
    renderFullRefreshCooldown();
  }

  function renderCollectorStatus(payload) {
    const collector = payload?.collector || payload || {};
    const stateValue = document.getElementById("collector-state-value");
    if (stateValue) {
      stateValue.textContent = collectorStateLabel(collector);
      stateValue.classList.toggle("status-ok", Boolean(collector.collector_running));
      stateValue.classList.toggle("status-error", !collector.collector_running);
      stateValue.classList.toggle("status-warning", false);
    }
    const currentCollection = collector.collection_running
      ? `${collector.collection_kind || "background"} for ${formatDuration(collector.collection_elapsed_seconds)}: ${collector.collection_activity || "working"}`
      : "no";
    setText("status-current-collection", currentCollection);
    // Recovery is a separate observation from collector liveness. Missing or
    // malformed evidence must not turn an accepted poll into a fresh "no".
    const recoveryRequired = collector.history_recovery_required;
    const lostNotice = typeof collector.history_lost_notice === "string" ? collector.history_lost_notice : "";
    const lostBanner = document.getElementById("history-lost-notice");
    // An unknown state keeps the last known notice.
    if (lostBanner && typeof recoveryRequired === "boolean") {
      lostBanner.textContent = recoveryRequired ? lostNotice : "";
      lostBanner.hidden = !lostBanner.textContent;
    }
    setText(
      "status-history-recovery-required",
      recoveryRequired === true && lostNotice
        ? "yes, the earlier history is gone and this database started empty"
        : recoveryRequired === true
        ? "yes, earlier history was quarantined and this database started empty"
        : recoveryRequired === false ? "no" : "unknown",
    );
    const recovery = document.getElementById("status-history-recovery-required");
    recovery?.classList?.toggle("status-error", recoveryRequired === true);
    recovery?.classList?.toggle("status-unknown", typeof recoveryRequired !== "boolean");
    const quarantinedAt = collector.history_quarantined_at;
    setText(
      "status-history-quarantined-at",
      quarantinedAt === null && recoveryRequired === false
        ? "never"
        : formatTimestamp(typeof quarantinedAt === "string" ? quarantinedAt : null, "not recorded"),
    );
    // #417: damage found at run time pauses collection; keep the card current.
    if (typeof collector.history_collection_paused === "boolean") {
      setText(
        "status-history-collection-paused",
        collector.history_collection_paused
          ? "yes, the database is damaged; nothing is written until it is recovered"
          : "no",
      );
      document.getElementById("status-history-collection-paused")?.classList?.toggle("status-error", collector.history_collection_paused);
    }
    setText("status-last-inventory-at", formatTimestamp(collector.last_inventory_at));
    // #927: the last known skipped scopes, with the reason. A root-only scan
    // keeps entries for scopes it did not revisit, so this is not only the
    // last scan.
    const skippedLabel = skippedScopesLabel(collector.last_skipped_scopes);
    setText("status-last-skipped-scopes", skippedLabel);
    document.getElementById("status-last-skipped-scopes")?.classList?.toggle(
      "status-error",
      skippedLabel !== "none" && skippedLabel !== "not recorded",
    );
    setText("status-failed-disks", failedDisksLabel(collector));
    document.getElementById("status-failed-disks")?.classList?.toggle(
      "status-error",
      collector.last_smart_failure_evidence_disks > 0,
    );
    setText("status-last-fast-metrics-at", formatTimestamp(collector.last_fast_metrics_at));
    setText("status-last-slow-metrics-at", formatTimestamp(collector.last_slow_metrics_at));
    setText("status-last-backup-at", formatTimestamp(collector.last_backup_at));
    setError("status-last-backup-error", collector.last_backup_error);
    setText("status-last-retention-at", formatTimestamp(collector.last_retention_at));
    setText("status-last-retention-duration", collectionDurationLabel(collector.last_retention_duration_seconds));
    setCount("status-last-retention-rows-removed", collector.last_retention_rows_removed);
    setText("status-last-retention-has-more", collector.last_retention_has_more ? "yes" : "no");
    setError("status-last-retention-error", collector.last_retention_error);
    setText("status-last-retention-skip-reason", statusValue(collector.last_retention_skip_reason, "no"));
    setText("status-last-retention-skip-until", formatTimestamp(collector.last_retention_skip_until, "not waiting"));
    setText("status-last-collection-duration", collectionDurationLabel(collector.last_collection_duration_seconds));
    setText("status-last-background-overrun", collector.last_background_overrun_seconds === 0 ? "no" : collectionDurationLabel(collector.last_background_overrun_seconds));
    setText("status-last-collection-inventory", collectionInventoryLabel(collector.last_collection_inventory_forced));
    setText("status-next-collection-at", formatTimestamp(collector.next_collection_at, "not scheduled"));
    setCount("status-background-failures", collector.background_consecutive_failures);
    setText("status-background-backoff", backoffLabel(collector.background_backoff_seconds_remaining));
    setText("status-background-backoff-until", formatTimestamp(collector.background_backoff_until, "not active"));
    setError("status-last-error", collector.last_error);
    setText("status-last-error-summary", statusValue(collector.last_error_summary, "nothing recorded"));
  }

  // #864: the health poll carries the same cached census summary the page
  // rendered, so a census that finishes, changes or fails authentication after
  // page load reaches the open card. Rendering only reads the payload; the
  // census itself runs in the service and polling never requests one. Missing
  // or malformed evidence keeps the last known card.
  function censusCount(value) {
    return Number.isInteger(value) && value >= 0 ? value : null;
  }

  function censusErrorsLabel(census) {
    const parts = [];
    for (const error of census.errors) {
      if (!error || typeof error !== "object") continue;
      const reason = String(error.reason);
      parts.push(error.segment_id ? `${error.segment_id}: ${reason}` : reason);
    }
    const omitted = census.errors_omitted;
    if (Number.isInteger(omitted) && omitted > 0) parts.push(`and ${omitted} more`);
    return parts.join("; ") || "none";
  }

  function renderSegmentCensus(census) {
    if (!census || typeof census !== "object" || Array.isArray(census)
        || census.state !== "census" || !Array.isArray(census.errors)) {
      return;
    }
    setCount("segment-census-indexed", censusCount(census.indexed));
    setCount("segment-census-unindexed", censusCount(census.unindexed));
    const candidates = censusCount(census.candidates);
    const candidateBytes = censusCount(census.candidate_bytes);
    setCount(
      "segment-census-candidates",
      candidates,
      ` (${candidateBytes === null ? "not counted yet" : formatBytes(candidateBytes)})`,
    );
    setText("segment-census-last-at", formatTimestamp(census.last_census_at, "not run yet"));
    // Plain text like the page render: the census is informational and never
    // marks history degraded.
    setText("segment-census-errors", censusErrorsLabel(census));
  }

  function renderOverview(payload) {
    if (!payload) {
      return;
    }
    const refresh = payload.refresh || {};
    setText("status-full-refresh-available", formatTimestamp(refresh.full_refresh_available_at, "now"));
    const counts = payload.counts || {};
    setCount("tracked-slots-value", counts.tracked_slots);
    setCount("slot-events-value", counts.event_count);
    setCount("metric-samples-value", counts.metric_sample_count);
    setCount("metric-rollups-value", counts.metric_rollup_count);
    updateFullRefreshCooldown(refresh.full_refresh_cooldown_seconds_remaining);
    setText("db-size-value", databaseSizeLabel(payload.database?.size_bytes ?? payload.database_size_bytes));
    // #597: the server formats these so the page and polling share one rule.
    if (typeof payload.database?.reclaimable_label === "string") {
      setText("db-reclaimable", `Free inside the file: ${payload.database.reclaimable_label}`);
    }
    if (typeof payload.database?.backup_footprint_label === "string") {
      setText("status-backup-footprint", payload.database.backup_footprint_label);
    }
    const storageDegraded = renderStorageDegraded(payload.degraded_reason);
    renderScopes(payload.scopes || [], storageDegraded);
  }

  // #833: the overview names why stored history shows nothing. A reason shows
  // the notice, null clears it, and missing or malformed evidence keeps the
  // last known notice. Returns whether the notice is showing.
  function renderStorageDegraded(reason) {
    const notice = document.getElementById("history-storage-degraded");
    if (!notice) return typeof reason === "string" && reason !== "";
    if (typeof reason === "string" && reason !== "") {
      notice.textContent = reason;
      notice.hidden = false;
    } else if (reason === null) {
      notice.textContent = "";
      notice.hidden = true;
    }
    return !notice.hidden && notice.textContent !== "";
  }

  function renderScopes(scopes, storageDegraded = false) {
    const body = document.getElementById("tracked-scopes-body");
    if (!body) {
      return;
    }
    const rows = Array.isArray(scopes) ? scopes : [];
    if (!rows.length) {
      const row = document.createElement("tr");
      const cell = document.createElement("td");
      cell.setAttribute("colspan", "6");
      // Nothing was read while storage is degraded; do not claim nothing was collected.
      cell.textContent = storageDegraded
        ? "Systems and enclosures are unavailable until stored history can be read."
        : "No slot history has been collected yet.";
      row.appendChild(cell);
      body.replaceChildren(row);
      return;
    }
    body.replaceChildren(...rows.map((scope) => {
      const row = document.createElement("tr");
      const cells = [
        statusValue(scope.system_label || scope.system_id, "unknown"),
        statusValue(scope.enclosure_label || scope.enclosure_id, "default"),
        formatCount(scope.tracked_slots),
        formatCount(scope.event_count),
        formatCount(scope.metric_sample_count),
        formatTimestamp(scope.last_seen_at),
      ];
      for (const [index, value] of cells.entries()) {
        const cell = document.createElement("td");
        if (index >= 2 && index <= 4 && value === "-") {
          cell.replaceChildren(missingCount());
        } else {
          cell.textContent = value;
        }
        row.appendChild(cell);
      }
      return row;
    }));
  }

  function renderCollectorBanner(payload) {
    if (!collectorBanner) {
      return;
    }
    const collector = payload?.collector || payload || {};
    const waiting = Number(collector.background_backoff_seconds_remaining || 0) > 0;
    collectorBanner.classList?.toggle("is-running", Boolean(collector.collection_running));
    collectorBanner.classList?.toggle("is-standby", !collector.collection_running && !waiting && Boolean(collector.collector_standby_notice));
    if (collector.collection_running) {
      const kind = collector.collection_kind || "background";
      const activity = collector.collection_activity || "working";
      const elapsed = formatDuration(collector.collection_elapsed_seconds);
      collectorBanner.textContent = `History ${kind} collection running for ${elapsed}: ${activity}.`;
      collectorBanner.hidden = false;
      return;
    }
    const backoffRemaining = Number(collector.background_backoff_seconds_remaining || 0);
    if (backoffRemaining > 0) {
      collectorBanner.textContent = `History collection paused for ${formatDuration(backoffRemaining)} after repeated failures.`;
      collectorBanner.hidden = false;
      return;
    }
    if (typeof collector.collector_standby_notice === "string" && collector.collector_standby_notice) {
      collectorBanner.textContent = collector.collector_standby_notice;
      collectorBanner.hidden = false;
      return;
    }
    collectorBanner.hidden = true;
    collectorBanner.textContent = "";
  }

  const READ_TIMEOUT_MS = 10000;
  const REFRESH_TIMEOUT_MS = 120000;
  let generation = 0;
  let sequence = 0;
  let collectorSequence = 0;
  let refreshRunning = false;
  let refreshUnknown = false;
  const healthPoll = { url: "/healthz", delay: 2000, timer: null, active: null };
  const overviewPoll = { url: "/api/history/overview", delay: 10000, timer: null, active: null };

  // Bound the entire operation, including body consumption. Abort alone is not
  // a settlement guarantee (and does not undo a POST on the server).
  function boundedRequest(url, options, timeout, consume) {
    const controller = new AbortController();
    let rejectCanceled;
    const canceled = new Promise((_resolve, reject) => { rejectCanceled = reject; });
    function cancel() {
      controller.abort();
      rejectCanceled(new Error("Request canceled or timed out"));
    }
    const timer = window.setTimeout(cancel, timeout);
    const work = (async () => {
      const response = await fetch(url, { ...options, signal: controller.signal });
      if (controller.signal.aborted) throw new Error("Request canceled");
      const payload = await consume(response);
      if (controller.signal.aborted) throw new Error("Request canceled");
      return payload;
    })();
    return {
      cancel,
      promise: Promise.race([work, canceled]).finally(() => window.clearTimeout(timer)),
    };
  }

  function markCollectorStale(reason) {
    setText("history-collector-freshness", `Collector status stale: ${reason}. Showing last known values.`);
    const stateValue = document.getElementById("collector-state-value");
    if (stateValue) {
      if (!stateValue.textContent.startsWith("Stale")) {
        stateValue.textContent = `Stale (last known: ${stateValue.textContent.trim()})`;
      }
      stateValue.classList.toggle("status-ok", false);
      stateValue.classList.toggle("status-error", false);
      stateValue.classList.toggle("status-warning", true);
    }
    const current = document.getElementById("status-current-collection");
    if (current && !current.textContent.startsWith("Stale")) {
      current.textContent = `Stale (last known: ${current.textContent})`;
    }
    if (collectorBanner) {
      collectorBanner.classList?.toggle("is-running", false);
      collectorBanner.classList?.toggle("is-standby", false);
      collectorBanner.hidden = false;
      collectorBanner.textContent = "Collector activity is stale; current activity is unknown.";
    }
  }

  function markOverviewStale(reason) {
    setText("history-overview-freshness", `Overview stale: ${reason}. Showing last known counts and systems.`);
  }

  function acceptCollector(payload, ticket) {
    // Health and overview share collector fields. A late older response (or
    // failure) must not replace a newer observation from either endpoint.
    if (ticket < collectorSequence) return;
    collectorSequence = ticket;
    renderCollectorStatus(payload);
    renderCollectorBanner(payload);
    setText("history-collector-freshness", "Collector status checked successfully.");
  }

  function schedulePoll(channel, delay = channel.delay) {
    window.clearTimeout(channel.timer);
    channel.timer = null;
    if (document.hidden || refreshRunning || channel.active) return;
    channel.timer = window.setTimeout(() => pollStatus(channel), delay);
  }

  function pollStatus(channel) {
    if (document.hidden || refreshRunning) return Promise.resolve();
    if (channel.active) return channel.active.promise;
    window.clearTimeout(channel.timer);
    channel.timer = null;
    const epoch = generation;
    const ticket = ++sequence;
    const request = boundedRequest(channel.url, { cache: "no-store" }, READ_TIMEOUT_MS, async (response) => {
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response.json();
    });
    channel.active = request;
    request.promise = request.promise.then((payload) => {
      if (epoch !== generation || document.hidden) return;
      if (!payload || typeof payload !== "object" || Array.isArray(payload)
          || typeof (payload.collector || payload).collector_running !== "boolean") {
        throw new Error("Invalid dashboard response");
      }
      acceptCollector(payload, ticket);
      if (channel === healthPoll) renderSegmentCensus(payload.segment_conversion);
      if (channel === overviewPoll) {
        renderOverview(payload);
        setText("history-overview-freshness", "Overview checked successfully.");
      }
    }).catch(() => {
      if (epoch !== generation || document.hidden) return;
      if (ticket >= collectorSequence) {
        collectorSequence = ticket;
        markCollectorStale("latest check failed or timed out");
      }
      if (channel === overviewPoll) markOverviewStale("latest check failed or timed out");
    }).finally(() => {
      if (channel.active !== request) return;
      channel.active = null;
      schedulePoll(channel);
    });
    return request.promise;
  }

  function pollCollectorStatus() {
    return pollStatus(healthPoll);
  }

  function pollOverviewStatus() {
    return pollStatus(overviewPoll);
  }

  function pauseReads() {
    generation += 1;
    for (const channel of [healthPoll, overviewPoll]) {
      window.clearTimeout(channel.timer);
      channel.timer = null;
      channel.active?.cancel();
      channel.active = null;
    }
  }

  function resumeReads() {
    if (document.hidden || refreshRunning) return;
    pollCollectorStatus();
    pollOverviewStatus();
  }

  async function runRefresh(mode) {
    if (refreshRunning || refreshUnknown || !buttons.length) return;
    refreshRunning = true;
    pauseReads();
    const epoch = generation;
    const ticket = ++sequence;
    buttons.forEach((button) => button.disabled = true);
    markCollectorStale("manual refresh in progress");
    markOverviewStale("manual refresh in progress");
    if (status) {
      status.className = "action-status";
      status.textContent = mode === "full"
        ? "Running full history refresh..."
        : "Running quick history refresh...";
    }
    try {
      const request = boundedRequest("/api/history/refresh", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode }),
      }, REFRESH_TIMEOUT_MS, async (response) => {
        const body = await response.text();
        let payload;
        try {
          payload = JSON.parse(body);
        } catch (_error) {
          // An unreadable success response does not prove a write failed.
          if (response.ok) throw new Error("Unreadable refresh response");
          payload = { detail: body || `HTTP ${response.status}` };
        }
        if (!response.ok || payload?.ok === false) {
          const error = new Error(payload?.detail || `Refresh failed with ${response.status}`);
          error.retryAfterSeconds = refreshCooldownFromFailure(response.status, payload);
          // Only the refresh handler's mode-bound failure envelope confirms
          // a completed collection failure. Generic 5xx/gateway errors do not.
          const applicationFailure = response.status === 500
            && payload?.ok === false
            && payload.mode === mode
            && payload.detail === `History ${mode} refresh failed; see service logs.`
            && typeof payload.collector?.collector_running === "boolean"
            && typeof payload.collector?.collection_running === "boolean"
            && payload.collector.last_error === payload.detail;
          error.confirmedFailure = response.status < 500 || applicationFailure;
          throw error;
        }
        if (payload?.ok !== true) throw new Error("Unconfirmed refresh response");
        return payload;
      });
      const payload = await request.promise;
      if (status) status.textContent = payload.detail || "History refresh completed.";
      // A visibility change invalidates UI data, not the write's outcome.
      if (epoch === generation && !document.hidden) {
        acceptCollector(payload, ticket);
        renderOverview(payload);
        setText("history-overview-freshness", "Overview checked successfully.");
      }
    } catch (error) {
      refreshUnknown = !error.confirmedFailure;
      if (error.retryAfterSeconds !== undefined) updateFullRefreshCooldown(error.retryAfterSeconds);
      if (status) {
        status.className = `action-status ${refreshUnknown ? "status-warning" : "status-error"}`;
        status.textContent = refreshUnknown
          ? "Refresh outcome unknown: collection may still be running. Verify collector status before reloading this page to enable another refresh. No automatic retry was sent."
          : `Refresh failed: ${error.message || error}`;
      }
    } finally {
      refreshRunning = false;
      buttons.forEach((button) => button.disabled = refreshUnknown);
      renderFullRefreshCooldown();
      resumeReads();
    }
  }

  if (typeof fullButton?.getAttribute === "function") {
    updateFullRefreshCooldown(fullButton.getAttribute("data-cooldown-seconds-remaining"));
  }
  const initialCollectorStatus = readInitialOverview();
  renderCollectorStatus(initialCollectorStatus);
  renderCollectorBanner(initialCollectorStatus);
  document.querySelectorAll("time[datetime]").forEach((element) => {
    element.textContent = formatTimestamp(element.getAttribute("datetime"));
  });
  if (document.hidden) {
    markCollectorStale("polling paused while page is hidden");
    markOverviewStale("polling paused while page is hidden");
  } else {
    schedulePoll(healthPoll);
    schedulePoll(overviewPoll);
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      pauseReads();
      markCollectorStale("polling paused while page is hidden");
      markOverviewStale("polling paused while page is hidden");
    } else {
      resumeReads();
    }
  });
  window.__HISTORY_DASHBOARD_POLL = {
    pollCollectorStatus,
    pollOverviewStatus,
  };
  fastButton?.addEventListener("click", () => runRefresh("fast"));
  fullButton?.addEventListener("click", () => runRefresh("full"));
})();
