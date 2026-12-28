// Advice never fills the field. A number entered for one layout or host is not a choice for another.
window.setupBmcBays = function setupBmcBays({ elements, state, isEditingLoadedSystem, getSystemById,
  currentPinnedProfile, collectSetupPayload, captureAdminEditorOperation, fetchJson }) {
  const group = document.getElementById("setup-bmc-numbering");
  const field = document.getElementById("setup-first-bmc-bay");
  const check = document.getElementById("setup-check-bmc-bays");
  const advice = document.getElementById("setup-bmc-advice");
  const prompt = "Check the BMC or enter its first bay number. Saving confirms this number.";
  const verify = "Press a locate light on one known bay to check the number. If it is wrong, remove this system and add it again under a new ID.";
  let previous;

  function sync(ipmiOnly, enabled) {
    if (enabled !== undefined) {
      elements.setupBmcHelp.textContent = ipmiOnly
        ? "For fixed bay numbers, choose a chassis layout in step 1 before saving. Detect automatically does not ask for a first bay number."
        : enabled ? "The management controller can operate disk and chassis lights." : "";
    }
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
    advice.textContent = editing ? "" : prompt;
    document.getElementById("setup-bmc-check-note").textContent = editing && saved == null
      ? "To use fixed bay numbers, add this server again as a new system with a new ID and confirm the first bay number. Your notes and History stay with the old system."
      : verify;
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
        method: "POST", readOnly: true, headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ label, platform, default_profile_id, truenas_host: "", bmc_enabled: true,
          bmc_host, bmc_username, bmc_password, bmc_verify_ssl, bmc_timeout_seconds }),
      });
      if (owner.owns() && previous === target) advice.textContent = result.advice || prompt;
    } catch (error) {
      if (owner.owns() && previous === target) advice.textContent = error.message;
    } finally {
      if (owner.owns()) check.disabled = Boolean(state.sessionStopped);
    }
  }

  function retire() {
    if (check.disabled) advice.textContent = prompt;
    check.disabled = Boolean(state.sessionStopped);
  }
  check.addEventListener("click", checkNumbers);
  return { field, sync, retire, choice: () => !field.disabled && field.value !== "" ? { first_bmc_bay_number: field.valueAsNumber } : {} };
};
