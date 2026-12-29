// Live page only: says when the bays on screen are old or a source failed.
// Age compares the read time with the server's clock. The browser only counts
// the time since the last answer, so a wrong clock there changes nothing.
(() => {
  // The server writes read and retry times in UTC for logs and /healthz.
  globalThis.localInventoryTimes = (text) => text.replace(
    /(\d{4}-\d{2}-\d{2})(?: (\d{2}:\d{2}:\d{2}) UTC|T(\d{2}:\d{2}:\d{2})(?:\.\d+)?(?:Z|\+00:00))/g,
    (_, day, utcTime, isoTime) => new Date(`${day}T${utcTime || isoTime}Z`).toLocaleString(undefined, { timeZoneName: "short" }),
  );

  const notice = document.getElementById("inventory-stale-notice");
  if (!notice) return;
  const action = document.getElementById("status-text");
  const chips = ["api-status-chip", "ssh-status-chip"].map((id) => document.getElementById(id));
  let serverAtStart = Date.parse(notice.dataset.serverTime) - performance.now();
  let timer;
  let redraw;
  let earlyRetry = "ready";

  function recheck() {
    if (!document.hidden) redraw?.();
  }
  document.addEventListener("visibilitychange", recheck);
  window.addEventListener("pageshow", recheck);

  globalThis.noteServerTime = (date) => {
    const sample = Date.parse(date) - performance.now();
    if (Number.isFinite(sample)) serverAtStart = sample;
  };

  // An old read is retried sooner once. Only a failed read that recovers allows
  // another, so no clock can make the page ask a host more often.
  globalThis.inventoryRefreshDelay = (state, interval) => {
    if (!state.inventoryStale || interval <= 15000 || earlyRetry !== "ready") return interval;
    earlyRetry = "used";
    return 15000;
  };

  function describe(snapshot, apiName) {
    const labels = { api: apiName || "API", ssh: "SSH", bmc: "BMC" };
    const failed = !snapshot.stale_notice ? [] : Object.keys(labels).filter((key) => {
      const source = snapshot.sources?.[key];
      return source && source.enabled !== false && !source.ok
        && !source.required_ok // only optional reads failed
        && !source.unavailable_reason; // a tool is missing on the host (#1941)
    });
    let reason = "This inventory is old.";
    if (failed.length) {
      const names = new Intl.ListFormat("en").format(failed.map((key) => labels[key]));
      reason = `${names} couldn't be read.`;
    } else if (snapshot.stale_notice) {
      reason = "The last refresh was incomplete.";
    }
    return {
      tone: failed.length ? "error" : "warning",
      text: `${reason} These bays were read at ${new Date(snapshot.last_updated).toLocaleString()}.`,
    };
  }

  // Returns whether the bays on screen are old or kept after a failed refresh.
  globalThis.renderInventoryAge = ({ snapshot, refreshIntervalSeconds }, apiName, renderStatus) => {
    window.clearTimeout(timer);
    redraw = renderStatus;
    if (snapshot.stale_notice) earlyRetry = "failed";
    else if (earlyRetry === "failed") earlyRetry = "ready";
    // Without a server time, count from the read itself.
    if (!Number.isFinite(serverAtStart)) serverAtStart = Date.parse(snapshot.last_updated) - performance.now();
    const age = serverAtStart + performance.now() - Date.parse(snapshot.last_updated);
    // Three intervals, between 5 and 15 minutes as on Storage Fabric, and
    // always room for two long custom intervals.
    const limit = Math.max(300, Math.min(900, refreshIntervalSeconds * 3), refreshIntervalSeconds * 2 + 30) * 1000;
    const stale = Boolean(snapshot.stale_notice) || age > limit;
    if (age <= limit) timer = window.setTimeout(recheck, Math.min(limit, limit - age) + 1);

    const { tone, text } = stale ? describe(snapshot, apiName) : { tone: "info", text: "" };
    if (notice.textContent !== text) notice.textContent = text;
    notice.dataset.tone = tone;
    notice.classList.toggle("hidden", !stale);
    if (!stale) {
      if (!action.textContent) action.textContent = "Ready.";
      return false;
    }
    // Only idle text gives way. A Locate or edit result stays.
    if (["Ready.", "Up to date."].includes(action.textContent)) action.textContent = "";
    for (const chip of chips) {
      if (!chip.classList.contains("ok")) continue;
      chip.classList.replace("ok", "partial");
      chip.textContent = chip.textContent.replace(/OK$/, "stale");
    }
    return true;
  };
})();
