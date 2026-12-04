// Installed only in the public demo. Both pages share the same saved scope.
(() => {
  const app = window.APP_BOOTSTRAP;
  const map = app.preloadedSasFabric;
  const page = document.getElementById("demo-storage-fabric");
  const enclosure = document.querySelector("body > .app-shell");
  const open = document.getElementById("demo-open-fabric");
  const systems = document.getElementById("system-select");
  const shelves = document.getElementById("enclosure-select");
  const PAGE = "#demo-storage-fabric";
  const OPENER = "#demo-open-fabric";
  window.SAS_FABRIC_BOOTSTRAP = {
    offline: true,
    snapshot: app.snapshot,
    fabric: map,
    smartSummaries: app.preloadedSmartSummariesBySlot,
    writePolicy: { enabled: false, reason: "Live actions are off in this saved copy." },
  };
  // Back returns to the button that opened the saved page.
  page.querySelectorAll("[data-fabric-back-link]").forEach((link) => { link.href = OPENER; });
  page.querySelector("#fabric-refresh-button").setAttribute("aria-describedby", "fabric-status-text");
  // The map belongs to one shelf. History can return to its fragment after
  // another shelf or system was chosen, so read the selection on every visit.
  function mapMatchesSelection() {
    return Boolean(map) && systems?.value === map.system_id
      && shelves?.value === `enclosure:${map.selected_enclosure_id}`;
  }
  function route(moveFocus) {
    const wanted = location.hash === PAGE;
    const show = wanted && mapMatchesSelection();
    if (wanted && !show) {
      // Keep the history entry but stop it naming a map this shelf lacks, so
      // the top-loader's own Open full page link navigates normally again.
      history.replaceState(history.state, "", OPENER);
    }
    const wasOpen = !page.hidden;
    page.hidden = !show;
    enclosure.hidden = show;
    if (show) {
      if (!wasOpen) {
        const topology = document.getElementById("fabric-mode-topology");
        if (topology && (topology.getAttribute?.("aria-pressed") === "true" || topology.classList?.contains?.("active"))) {
          topology.click?.();
        }
      }
      if (moveFocus) document.getElementById("fabric-mode-lanes").focus();
      window.scrollTo(0, 0);
    } else if (wasOpen) {
      window.SasFabricTopology?.release();
      document.body?.classList?.remove("fabric-topology-mode");
      if (moveFocus && !open.classList.contains("hidden")) open.focus();
    }
  }
  // The enclosure page's own listeners run first and restore the system.
  window.addEventListener("hashchange", () => route(true));
  window.addEventListener("popstate", () => route(true));
  route(false);
})();
