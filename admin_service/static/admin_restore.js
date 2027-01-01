// Finish or undo an interrupted restore, beside the notice that names it (#2106).
window.setupInterruptedRestore = function setupInterruptedRestore({ state, fetchJson, confirmAction, describeMaintenanceOutcome, setBanner, refreshState, redraw }) {
  // Both requests read the whole History to compare it.
  const timeoutMs = 30 * 60 * 1000;
  let checked = null;
  let busy = "";

  function button(label, run, danger = false) {
    const node = document.createElement("button");
    node.type = "button";
    node.className = `button ${danger ? "danger" : "secondary"} small`;
    node.textContent = label;
    node.disabled = Boolean(busy || state.sessionStopped);
    node.addEventListener("click", () => void run(node));
    return node;
  }

  function line(...parts) {
    const node = document.createElement("p");
    node.append(...parts);
    return node;
  }

  function render(item) {
    if (busy) item.append(line(busy));
    else if (!checked) item.append(line(button("Finish or undo", check)));
    else {
      item.append(line(checked.message));
      checked.choices.forEach((option) => item.append(line(button(option.label, () => settle(option), true), ` ${option.effect}`)));
      if (!checked.choices.length) item.append(line(button("Check again", check)));
    }
  }

  function show(text) {
    busy = text;
    redraw();
  }

  async function check() {
    show("Checking the files. With a large History this can take a few minutes.");
    try {
      checked = await fetchJson("/api/admin/restore/interrupted/check", { method: "POST", readOnly: true, timeoutMs });
    } catch (error) {
      checked = null;
      setBanner(`The interrupted restore could not be checked. ${error.message}`, "error");
    }
    show("");
  }

  async function settle(option) {
    const unpaused = Boolean(state.restoreWithoutDocker);
    const services = unpaused
      ? "Admin can't pause the main UI and History here. Stop both yourself before you continue."
      : "Admin pauses the main UI and History for this, if they are running, and starts again what it paused. What is already stopped stays stopped.";
    if (busy || !(await confirmAction(`${option.label}?`, `${option.effect}\n\n${services}`, option.label))) return;
    show("Working. Keep Admin running. If it is stopped anyway, this can be repeated.");
    let message;
    let tone = "success";
    try {
      const payload = await fetchJson("/api/admin/restore/interrupted", {
        method: "POST", timeoutMs, headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ choice: option.choice, confirm_unpaused: unpaused }),
      });
      const outcome = describeMaintenanceOutcome({
        stopped: payload.stopped_containers, restarted: payload.restarted_containers,
        failures: Object.keys(payload.restart_failures || {}).join(","),
      });
      const pauses = outcome.sentence.charAt(0).toUpperCase() + outcome.sentence.slice(1);
      message = [payload.detail, pauses, payload.next_step].filter(Boolean).join(" ");
      if (payload.next_step) tone = "warning";
      if (!outcome.ok) tone = "error";
    } catch (error) {
      message = error.message;
      tone = "error";
    }
    checked = null;
    busy = "";
    // The refresh draws the notice again, or removes it.
    await refreshState({ quiet: true });
    redraw();
    setBanner(message, tone);
  }

  return { render };
};
