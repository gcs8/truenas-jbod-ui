// Advice never fills the field. A number entered for one layout or host is not a choice for another.
window.setupBmcBays = function setupBmcBays({ elements, state, isEditingLoadedSystem, getSystemById,
  currentPinnedProfile, collectSetupPayload, captureAdminEditorOperation, fetchJson }) {
  const group = document.getElementById("setup-bmc-numbering");
  const field = document.getElementById("setup-first-bmc-bay");
  const check = document.getElementById("setup-check-bmc-bays");
  const advice = document.getElementById("setup-bmc-advice");
  const prompt = "Check the BMC or enter its first bay number. Saving confirms this number. It cannot be changed yet.";
  let previous;

  function sync() {
    const profile = currentPinnedProfile();
    const editing = isEditingLoadedSystem();
    group.hidden = elements.setupPlatform.value !== "ipmi" || !profile?.needs_bmc_number;
    field.disabled = group.hidden || editing;
    check.classList.toggle("hidden", editing);
    const saved = editing ? getSystemById(state.loadedSystemId)?.first_bmc_bay_number : null;
    const target = JSON.stringify([state.setupEditorGeneration, group.hidden, editing, saved, elements.setupSystemId.value,
      elements.setupBmcHost.value, profile?.id, profile?.slot_layout, profile?.slot_hints]);
    if (target === previous) return;
    previous = target;
    field.value = saved ?? "";
    advice.textContent = editing
      ? `${saved == null ? "Bays can shift when a disk is added or removed. " : ""}Changing the first bay number for existing systems will be available later.`
      : prompt;
  }

  async function checkNumbers() {
    sync();
    if (field.disabled || check.disabled) return;
    const { label, platform, default_profile_id, bmc_host, bmc_username, bmc_password,
      bmc_verify_ssl, bmc_timeout_seconds } = collectSetupPayload();
    if (!label || !bmc_host || !bmc_username || !bmc_password) {
      advice.textContent = "Enter the system label, BMC host, username and password before checking.";
      return;
    }
    const owner = captureAdminEditorOperation("bmc-bays");
    const target = previous;
    check.disabled = true;
    advice.textContent = "Reading BMC bay numbers...";
    try {
      const result = await fetchJson("/api/admin/system-setup/bmc-bays", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label, platform, default_profile_id, truenas_host: "", bmc_enabled: true,
          bmc_host, bmc_username, bmc_password, bmc_verify_ssl, bmc_timeout_seconds }),
      });
      if (owner.owns() && previous === target) advice.textContent = result.advice || prompt;
    } catch {
      if (owner.owns() && previous === target) advice.textContent = "BMC bay numbers not read. Check the connection settings.";
    } finally {
      if (!owner.owns() && previous === target) advice.textContent = prompt;
      check.disabled = Boolean(state.sessionStopped);
    }
  }

  check.addEventListener("click", checkNumbers);
  return { field, sync, choice: () => !field.disabled && field.value !== "" ? { first_bmc_bay_number: field.valueAsNumber } : {} };
};
