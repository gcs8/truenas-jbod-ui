// Installed only in the public demo. Both pages share the same frozen scope.
(() => {
  const app = window.APP_BOOTSTRAP;
  const page = document.getElementById("demo-storage-fabric");
  const enclosure = document.getElementById("demo-enclosure-page");
  const open = document.getElementById("demo-open-fabric");
  window.SAS_FABRIC_BOOTSTRAP = {
    offline: true,
    snapshot: app.snapshot,
    fabric: app.preloadedSasFabric,
    smartSummaries: app.preloadedSmartSummariesBySlot,
    writePolicy: { enabled: false, reason: "Live actions are off in this saved copy." },
  };
  function route(moveFocus) {
    const show = location.hash === "#demo-storage-fabric";
    const wasOpen = !page.hidden;
    page.hidden = !show;
    enclosure.hidden = show;
    if (show) {
      if (moveFocus) document.getElementById("fabric-mode-lanes").focus();
      window.scrollTo(0, 0);
    } else if (wasOpen && moveFocus) {
      open.focus();
    }
  }
  window.addEventListener("hashchange", () => route(true));
  route(false);
})();
