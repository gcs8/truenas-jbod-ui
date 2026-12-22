// Live page only. Age the displayed read, not the last successful HTTP
// request. No polling: one boundary timer, independent of request completion.
(() => {
  const banner = document.getElementById("inventory-stale-notice");
  if (!banner) return;
  let timer;
  let redraw;

  function recheck() {
    if (!document.hidden) redraw?.();
  }

  document.addEventListener("visibilitychange", recheck);
  window.addEventListener("pageshow", recheck);

  globalThis.renderInventoryAge = (snapshot, refreshSeconds, renderStatus) => {
    window.clearTimeout(timer);
    redraw = renderStatus;
    const readAt = Date.parse(snapshot.last_updated);
    const age = Date.now() - readAt;
    // Storage Fabric's three intervals (5–15 min), using the active page
    // setting. A custom longer interval also needs time for revalidation.
    const interval = Number(refreshSeconds) || Number(snapshot.refresh_interval_seconds) || 30;
    const limit = Math.max(300, Math.min(900, interval * 3), interval * 2 + 30) * 1000;
    let message = snapshot.stale_notice || "";
    if (!message) {
      if (!Number.isFinite(age) || age < -120000) {
        message = "The inventory read time is unknown. Refresh before acting on these bays.";
      } else if (age > limit) {
        message = `Showing cached inventory read at ${new Date(readAt).toLocaleString()}. Refresh before acting on these bays.`;
      } else if (!document.hidden) {
        timer = window.setTimeout(recheck, Math.min(2147483647, limit - Math.max(0, age) + 1));
      }
    }
    // Only retire a previous refresh success, never a Locate or edit result.
    const action = document.getElementById("status-text");
    if (message && action?.textContent === "Up to date.") action.textContent = "";
    if (banner.textContent !== message) banner.textContent = message;
    banner.classList.toggle("hidden", !message);
    return Boolean(message);
  };
})();
