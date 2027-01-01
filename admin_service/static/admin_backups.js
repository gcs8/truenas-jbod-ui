// Backups library page for the admin (#398).
//
// Lists the backup copies the server keeps (here and on remote targets) and
// drives verify / download / keep / restore-from-server / back up now / clean
// up against /api/admin/backups*. Vanilla JS, no framework. admin.js mounts it
// with its own request and wording helpers so errors, timeouts and the restore
// confirmation read the same as the rest of the page.
//
// Never render a filesystem path or a credential: the API returns opaque ids,
// and anything free-form (error details, reasons, change subjects) goes
// through scrubText before it reaches the page. The one exception is the
// settings editor (#573), which edits the operator's own target settings
// (host, share, root folder). Even there, credentials stay file-only: the
// server reports each *_file secret as present or missing, never its path or
// contents, and a secret is only ever replaced by naming a file path.
(function (root, factory) {
  const api = factory(typeof module === "object" && module.exports ? require("./admin_backup_model.js") : root.AdminBackupModel);
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  } else {
    root.AdminBackupLibrary = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function (backupModel) {
  "use strict";

  const API_ROOT = "/api/admin/backups";
  const CLASS_LABELS = { config: "Settings backups", full: "Full backups" };
  const CLASS_SHORT = { config: "Settings", full: "Full" };
  const CLASS_HELP = {
    config: "After settings change. No History, SSH keys, TLS trust or known hosts.",
    full: "Settings and History. New schedules in Admin include private keys in local and offsite copies. Existing schedules need opt-in under Edit settings. Keep the passphrase off this server. Without it, no scheduled backup runs.",
  };
  const LONG_TIMEOUT_MS = 15 * 60 * 1000;
  // #1188: the one thing the page says when no usable answer to a clean-up
  // came back (the words match the admin route's detail). Nothing later
  // replaces it: no read can tell what this request did.
  const CLEANUP_NO_ANSWER = "No answer came back for this clean-up. It may have run, may still be running, or may not have "
    + "started. Reload this page in a few minutes and check Last clean-up before starting another.";
  // Another run held the scheduler. Its refusal does not say whether that run
  // is a backup or a clean-up, so promise nothing about where its result shows.
  const CLEANUP_BUSY = "A backup or clean-up is already running on the backup service, so this clean-up did not start "
    + "and deleted nothing. Open Clean up again after it finishes.";
  // The admin service never reached the scheduler, so nothing was sent.
  const CLEANUP_NOT_STARTED = "Clean up did not start: The backup scheduler service is not available.";
  // A whole result, by the lists and failed entry the admin apply route checks
  // before forwarding one: five lists of ids, and failed absent, null, or naming
  // an id and an error. Two differences from the route: an answer naming a state
  // is never a result here (the route does not look at state), and ok is not
  // checked here (the transport has already settled it as false).
  const CLEANUP_RESULT_LISTS = ["deleted", "already_missing", "not_attempted", "downgraded", "kept_after_replan"];
  function isCleanupResult(value) {
    const failed = value?.failed;
    return typeof value?.state !== "string"
      && CLEANUP_RESULT_LISTS.every((key) => Array.isArray(value?.[key]) && value[key].every((item) => typeof item === "string"))
      && (failed === null || failed === undefined || (typeof failed?.id === "string" && typeof failed?.error === "string"));
  }

  // ---------------------------------------------------------------- model --
  // The rest of the pure model is admin_backup_model.js, which the page loads first.

  const {
    CLASSES, STATE_LABELS, scrubText, validId, providerLabel, locationLabel, isRestorable, canDownload, stateLabel,
    groupArtifacts, humanKey, describePolicy, humanizePlanReason, normalizePlan, verifiedDetailText, lastRunSummary,
    lastCheckSummary, cleanupSummary, shortHash, SECRET_LABELS, BOOLEAN_TARGET_FIELDS, NUMBER_TARGET_FIELDS,
    NULLABLE_CLASS_FIELDS, secretStateText, buildPolicyPayload,
  } = backupModel;

  function artifactUrl(id, suffix = "") {
    if (!validId(id)) {
      throw new Error("That backup id is not valid.");
    }
    return `${API_ROOT}/${encodeURIComponent(id)}${suffix}`;
  }

  function targetUrl(id) {
    if (!validId(id)) {
      throw new Error("That target id is not valid.");
    }
    return `${API_ROOT}/targets/${encodeURIComponent(id)}/test`;
  }

  const model = {
    buildPolicyPayload,
    secretStateText,
    scrubText,
    validId,
    artifactUrl,
    targetUrl,
    providerLabel,
    locationLabel,
    isRestorable,
    canDownload,
    stateLabel,
    groupArtifacts,
    describePolicy,
    humanizePlanReason,
    normalizePlan,
    lastRunSummary,
    cleanupSummary,
  };

  // ------------------------------------------------------------ controller --

  function createBackupLibrary(deps) {
    const doc = deps.document;
    const els = deps.elements || {};
    const fmtBytes = deps.formatBytes || ((value) => `${value} B`);
    const fmtTime = deps.formatLocalTimestamp || ((value) => String(value || "-"));
    const setBanner = deps.setBanner || (() => {});
    const confirmFn = deps.confirm || (() => false);
    const isStopped = deps.isStopped || (() => false);
    const state = {
      data: null,
      loading: false,
      loadError: "",
      pending: new Map(),
      targetResults: new Map(),
      dialogReturnFocus: null,
      loadPromise: null,
    };

    function el(tag, attrs = {}, ...children) {
      const node = doc.createElement(tag);
      Object.keys(attrs).forEach((key) => {
        const value = attrs[key];
        if (value === undefined || value === null || value === false) return;
        if (key === "className") node.className = value;
        else if (key === "text") node.textContent = String(value);
        else if (key === "dataset") Object.assign(node.dataset, value);
        else if (key === "disabled") node.disabled = Boolean(value);
        else node.setAttribute(key, value === true ? "" : String(value));
      });
      children.flat(Infinity).forEach((child) => {
        if (child === null || child === undefined || child === false) return;
        node.append(typeof child === "string" ? doc.createTextNode(child) : child);
      });
      return node;
    }

    function button(label, { action, id, cls = "secondary small", title, disabled, extra = {} } = {}) {
      return el("button", {
        type: "button",
        className: `button ${cls}`,
        text: label,
        title,
        disabled: disabled || isStopped(),
        dataset: { backupAction: action, backupId: id || "", ...extra },
      });
    }

    // False when the backup service is not deployed or not reachable; the
    // list is then empty and nothing can be run.
    function available() {
      return Boolean(state.data) && state.data.available !== false;
    }

    function targets() {
      return Array.isArray(state.data?.targets) ? state.data.targets : [];
    }

    function artifacts() {
      return Array.isArray(state.data?.artifacts) ? state.data.artifacts : [];
    }

    function findArtifact(id) {
      return artifacts().find((item) => item && item.id === id) || null;
    }

    function setStatus(text) {
      if (els.status) els.status.textContent = text;
    }

    // One in-flight request per key; a second click returns the same promise.
    function once(key, work) {
      if (state.pending.has(key)) return state.pending.get(key);
      const promise = Promise.resolve().then(work).finally(() => {
        state.pending.delete(key);
        render();
      });
      state.pending.set(key, promise);
      render();
      return promise;
    }

    function isPending(key) {
      return state.pending.has(key);
    }

    function errorText(error) {
      // The admin answers 503 for backup actions when the backup scheduler
      // service isn't deployed; say that plainly instead of a bare status.
      if (error?.status === 503) {
        return "The backup scheduler isn't running on this server.";
      }
      return scrubText(error?.message || String(error));
    }

    // ------------------------------------------------------------- load --

    // One list read at a time: plain callers share the read in flight. A caller
    // that just changed something (fresh) queues one follow-up read instead, so
    // it never settles on a reply that started before its write (#1200).
    function load({ quiet = false, fresh = false } = {}) {
      if (state.loadQueued) return state.loadQueued;
      if (state.loadPromise) {
        if (!fresh) return state.loadPromise;
        state.loadQueued = state.loadPromise
          .catch(() => {})
          .then(() => startLoad({ quiet }));
        return state.loadQueued;
      }
      return startLoad({ quiet });
    }

    function startLoad({ quiet }) {
      state.loadQueued = null;
      state.loading = true;
      if (!quiet) setStatus("Loading backups...");
      const run = (async () => {
        try {
          const payload = await deps.fetchJson(API_ROOT);
          state.data = {
            classes: payload.classes && typeof payload.classes === "object" ? payload.classes : {},
            targets: Array.isArray(payload.targets) ? payload.targets : [],
            artifacts: Array.isArray(payload.artifacts) ? payload.artifacts : [],
            storage: payload.storage && typeof payload.storage === "object" ? payload.storage : {},
            available: payload.available !== false,
            passphraseConfigured: typeof payload.passphrase_configured === "boolean" ? payload.passphrase_configured : null,
            detail: typeof payload.detail === "string" ? payload.detail : "",
            running: payload.running && CLASSES.includes(payload.running.backup_class) ? payload.running : null,
            // A manual clean-up runs as "lifecycle" (#1188).
            cleanupRunning: payload.running?.backup_class === "lifecycle",
          };
          state.loadError = "";
          const count = state.data.artifacts.length;
          const parts = [];
          if (!state.data.available) {
            parts.push(state.data.detail ? `Backups aren't available: ${scrubText(state.data.detail)}` : "Backups aren't set up on this server.");
          } else {
            parts.push(count ? `${count} backup ${count === 1 ? "copy" : "copies"}.` : "No backups yet.");
          }
          if (state.data.running) {
            parts.push(`A ${CLASS_SHORT[state.data.running.backup_class].toLowerCase()} backup is running.`);
          }
          if (state.data.cleanupRunning) parts.push("A clean-up is running.");
          setStatus(parts.join(" "));
          const cleanup = state.data.available ? cleanupSummary(payload.grooming, state.data.targets, fmtTime) : null;
          if (cleanup && els.status) els.status.append(" ", el("span", { className: `backup-run-status ${cleanup.tone}`, text: cleanup.text }));
          if (els.status) {
            for (const warning of Array.isArray(payload.warnings) ? payload.warnings : []) {
              els.status.append(" ", el("span", { className: "backup-run-status is-warning", text: scrubText(warning) }));
            }
            for (const problem of Array.isArray(payload.problems) ? payload.problems : []) {
              els.status.append(" ", el("span", { className: "backup-run-status is-bad", text: scrubText(problem) }));
            }
            // #2059: offered beside the lost History, unless starting over would not help.
            if (payload.can_start_over === true) els.status.append(" ", button("Start over", { action: "start-over" }));
            // Why older copies stay (#1965). Not a problem, so no problem colour.
            for (const notice of Array.isArray(payload.notices) ? payload.notices : []) {
              els.status.append(" ", el("span", { text: scrubText(notice) }));
            }
          }
          scheduleRunningPoll();
        } catch (error) {
          state.loadError = error?.status === 404
            ? "This admin version has no backup list."
            : `Couldn't load backups: ${errorText(error)}`;
          setStatus(state.loadError);
          // A run known to be in progress keeps polling past one failed read.
          scheduleRunningPoll();
        } finally {
          state.loading = false;
          render();
        }
      })().finally(() => {
        if (state.loadPromise === run) state.loadPromise = null;
      });
      state.loadPromise = run;
      return run;
    }

    // While a backup or clean-up runs, re-read the list now and then so the
    // result shows without a manual reload. Stops once nothing is running.
    const POLL_MS = deps.pollMs || 5000;
    function scheduleRunningPoll() {
      const waiting = state.data?.running || state.data?.cleanupRunning;
      if (state.pollTimer || !waiting || isStopped() || !deps.setTimeout) return;
      state.pollTimer = deps.setTimeout(() => {
        state.pollTimer = null;
        // A hidden tab skips the request but keeps polling, so returning to it shows the result.
        if (deps.isVisible && !deps.isVisible()) {
          scheduleRunningPoll();
          return;
        }
        void load({ quiet: true });
      }, POLL_MS);
    }

    // ----------------------------------------------------------- render --

    function render() {
      renderPolicies();
      renderTargets();
      renderStorage();
      renderArtifacts();
      if (els.refreshButton) els.refreshButton.disabled = state.loading || isStopped();
      if (els.cleanupButton) els.cleanupButton.disabled = !available() || isPending("cleanup") || isStopped();
      if (els.editButton) els.editButton.disabled = isStopped();
    }

    function renderPolicies() {
      if (!els.policies) return;
      const classes = state.data?.classes || {};
      const cards = CLASSES.map((backupClass) => {
        const policy = available() ? classes[backupClass] : null;
        const rows = describePolicy(policy, targets(), fmtTime);
        const list = rows.length
          ? el("dl", { className: "backup-policy-list" }, rows.map(([term, value]) => [el("dt", { text: term }), el("dd", { text: value })]))
          : el("p", { className: "subtle", text: policy ? "No settings." : "Scheduler settings unavailable." });
        const runKey = `run:${backupClass}`;
        const running = isPending(runKey) || state.data?.running?.backup_class === backupClass;
        return el("section", { className: "preview-card backup-policy-card", "aria-labelledby": `backup-policy-${backupClass}` },
          el("div", { className: "preview-card-header" },
            el("h3", { id: `backup-policy-${backupClass}`, text: CLASS_LABELS[backupClass] }),
            button(running ? "Backing up..." : "Back up now", {
              action: "run",
              extra: { backupClass },
              cls: "small",
              disabled: !available() || Boolean(state.data?.running) || isPending(runKey),
            })),
          el("p", { className: "subtle action-note", text: CLASS_HELP[backupClass] }),
          list);
      });
      els.policies.replaceChildren(...cards);
    }

    function renderTargets() {
      if (!els.targets) return;
      const list = targets();
      if (!available()) {
        els.targets.replaceChildren();
        return;
      }
      if (!list.length) {
        els.targets.replaceChildren(el("p", { className: "subtle", text: "No remote targets. Backups stay on this server." }));
        return;
      }
      const rows = list.map((target) => {
        const lastRun = lastRunSummary(target.last_run);
        const tested = state.targetResults.get(target.id);
        const testKey = `test:${target.id}`;
        return el("tr", { dataset: { targetId: target.id } },
          el("th", { scope: "row", text: scrubText(target.label || target.id) }),
          el("td", {},
            providerLabel(target.provider),
            target.transport_encrypted === false ? [" ", el("span", { className: "badge backup-plain-badge", text: "Unencrypted" })] : null),
          el("td", { text: target.enabled === false ? "Off" : "On" }),
          el("td", {},
            el("span", { className: `backup-run-status ${lastRun.tone}`, text: lastRun.text }),
            lastRun.at ? el("span", { className: "subtle", text: ` (${fmtTime(lastRun.at)})` }) : null),
          el("td", {},
            button(isPending(testKey) ? "Testing..." : "Test", { action: "test-target", id: target.id, disabled: isPending(testKey) }),
            tested ? el("span", { className: `backup-test-result ${tested.ok ? "is-ok" : "is-bad"}`, role: "status", text: ` ${tested.text}` }) : null));
      });
      els.targets.replaceChildren(el("div", { className: "backup-table-scroll", role: "region", "aria-label": "Backup targets", tabindex: "0" }, el("table", { className: "backup-table" },
        el("caption", { className: "visually-hidden", text: "Backup targets" }),
        el("thead", {}, el("tr", {},
          ["Target", "Type", "Status", "Last run", ""].map((label) => el("th", { scope: "col", text: label })))),
        el("tbody", {}, rows))));
    }

    function renderStorage() {
      if (!els.storage) return;
      const storage = state.data?.storage || {};
      const keys = Object.keys(storage).filter((key) => validId(key));
      if (!keys.length) {
        els.storage.replaceChildren(state.data ? el("p", { className: "subtle", text: "Nothing stored yet." }) : "");
        return;
      }
      keys.sort((a, b) => (a === "local" ? -1 : b === "local" ? 1 : a.localeCompare(b)));
      els.storage.replaceChildren(el("div", { className: "backup-table-scroll", role: "region", "aria-label": "Space used per location", tabindex: "0" }, el("table", { className: "backup-table" },
        el("caption", { className: "visually-hidden", text: "Space used per location" }),
        el("thead", {}, el("tr", {}, ["Location", "Settings", "Full", "Copies"].map((label) => el("th", { scope: "col", text: label })))),
        el("tbody", {}, keys.map((key) => {
          const usage = storage[key] || {};
          return el("tr", {},
            el("th", { scope: "row", text: locationLabel(key, targets()) }),
            el("td", { text: fmtBytes(usage.config_bytes) }),
            el("td", { text: fmtBytes(usage.full_bytes) }),
            el("td", { text: String(Number(usage.count) || 0) }));
        })))));
    }

    function renderArtifacts() {
      if (!els.artifacts) return;
      if (!state.data) {
        els.artifacts.replaceChildren(state.loadError ? el("p", { className: "subtle", text: state.loadError }) : "");
        return;
      }
      const groups = groupArtifacts(artifacts());
      els.artifacts.replaceChildren(...CLASSES.map((backupClass) => {
        const rows = groups[backupClass];
        const headingId = `backup-artifacts-${backupClass}`;
        const body = rows.length
          ? el("div", { className: "backup-table-scroll", role: "region", "aria-labelledby": headingId, tabindex: "0" }, el("table", { className: "backup-table backup-artifact-table", "aria-labelledby": headingId },
            el("thead", {}, el("tr", {},
              ["Date", "Size", "Location", "Verified", "State", "Kept", "Actions"].map((label) => el("th", { scope: "col", text: label })))),
            el("tbody", {}, rows.map(renderArtifactRow))))
          : el("p", { className: "subtle", text: "None yet." });
        return el("section", { className: "backup-artifact-group", dataset: { backupClass } },
          el("h3", { id: headingId, text: `${CLASS_LABELS[backupClass]} (${rows.length})` }),
          body);
      }));
    }

    function renderArtifactRow(artifact) {
      const restorable = isRestorable(artifact);
      const labels = { ssh_keys: "SSH keys", tls_trust: "TLS trust", known_hosts: "Known hosts" };
      const keys = Array.isArray(artifact.key_groups)
        ? Object.keys(labels).filter((key) => artifact.key_groups.includes(key)).map((key) => labels[key]).join(", ") || "No keys or trust files"
        : "Keys and trust: not recorded";
      const id = validId(artifact.id) ? artifact.id : "";
      const busy = (key) => isPending(`${key}:${id}`);
      const kept = artifact.preserved
        ? el("span", { className: "badge backup-kept-badge", title: artifact.preserve_reason ? scrubText(artifact.preserve_reason) : undefined, text: "Kept" },
        )
        : null;
      const keptReason = artifact.preserved && artifact.preserve_reason
        ? el("span", { className: "subtle backup-kept-reason", text: ` ${scrubText(artifact.preserve_reason)}` })
        : artifact.kept_elsewhere ? el("span", { className: "subtle", text: "Marked keep at another destination" }) : null;
      const actions = el("div", { className: "backup-row-actions" },
        button("Details", { action: "details", id, disabled: !id }),
        button(busy("verify") ? "Verifying..." : "Verify", { action: "verify", id, disabled: !id || busy("verify") || artifact.state === "missing" }),
        canDownload(artifact) && id
          ? el("a", { className: "button secondary small", href: artifactUrl(id, "/download"), download: "", dataset: { backupAction: "download", backupId: id } }, "Download")
          : null,
        artifact.preserved
          ? button("Stop keeping", { action: "unpreserve", id, disabled: !id || busy("preserve") })
          : button("Keep", { action: "preserve", id, disabled: !id || busy("preserve"), title: "Keep this copy when cleaning up" }),
        button("Restore", {
          action: "restore",
          id,
          cls: "danger small",
          disabled: !id || !restorable,
          title: restorable ? undefined : "This copy can't be restored",
        }));
      return el("tr", { dataset: { artifactId: id, restorable: restorable ? "true" : "false" }, className: restorable ? "" : "is-not-restorable" },
        el("td", {}, fmtTime(artifact.created_at),
          artifact.backup_class === "full" ? el("div", { className: "subtle", text: keys }) : null),
        el("td", { text: fmtBytes(artifact.size) }),
        el("td", { text: locationLabel(artifact.location, targets()) }),
        el("td", { text: verifiedDetailText(artifact) }),
        el("td", { className: `backup-state is-${STATE_LABELS[artifact.state] ? artifact.state : "unknown"}`, text: stateLabel(artifact) }),
        el("td", {}, kept, keptReason),
        el("td", {}, actions));
    }

    // ---------------------------------------------------------- dialogs --

    function focusDialogDefault(container, preferInput = false) {
      if (!container) return;
      const danger = Boolean(container.querySelector(".danger"));
      const target = (preferInput && !danger && container.querySelector("input, textarea"))
        || container.querySelector("[data-dialog-initial-focus]")
        || (danger && container.querySelector('[data-backup-action="dialog-cancel"]'))
        || container.querySelector("[data-dialog-primary]")
        || container.querySelector('[data-backup-action="dialog-cancel"]')
        || container.querySelector("button");
      target?.focus?.();
    }

    function openDialog(title, bodyNodes, footerNodes, trigger) {
      const dialog = els.dialog;
      if (!dialog) return null;
      state.dialogGeneration = (state.dialogGeneration || 0) + 1;
      state.dialogReturnFocus = trigger || doc.activeElement || null;
      const titleId = "backup-dialog-title";
      const bodyId = "backup-dialog-body";
      dialog.setAttribute("aria-labelledby", titleId);
      dialog.setAttribute("aria-describedby", bodyId);
      dialog.replaceChildren(
        el("h2", { id: titleId, text: title }),
        el("div", { id: bodyId, className: "backup-dialog-body" }, bodyNodes),
        el("p", { className: "subtle action-note backup-dialog-result", role: "status", "aria-live": "polite" }),
        el("div", { className: "button-row backup-dialog-actions" }, footerNodes));
      if (!dialog.open) {
        if (typeof dialog.showModal === "function") dialog.showModal();
        else dialog.setAttribute("open", "");
      }
      focusDialogDefault(dialog, true);
      return dialog;
    }

    function dialogResult(text, tone = "") {
      const node = els.dialog?.querySelector(".backup-dialog-result");
      if (node) {
        node.textContent = text;
        // A problem result carries the same tone as its banner (#1188).
        node.className = `subtle action-note backup-dialog-result${tone ? ` ${tone}` : ""}`;
      }
      return node;
    }

    function setDialogActions(...nodes) {
      const row = els.dialog?.querySelector(".backup-dialog-actions");
      row?.replaceChildren(...nodes);
      focusDialogDefault(row);
    }

    // A slow response must only touch the dialog that asked for it. Each open
    // or close starts a new generation; a scope from an older one is inert.
    function dialogScope() {
      const generation = state.dialogGeneration || 0;
      const live = () => generation === (state.dialogGeneration || 0) && Boolean(els.dialog?.open);
      return {
        generation,
        live,
        result: (text, tone) => (live() ? dialogResult(text, tone) : null),
        actions: (...nodes) => {
          if (live()) setDialogActions(...nodes);
        },
        body: () => (live() ? els.dialog.querySelector(".backup-dialog-body") : null),
      };
    }

    function closeDialog() {
      const dialog = els.dialog;
      if (!dialog) return;
      state.dialogGeneration = (state.dialogGeneration || 0) + 1;
      dialog.querySelectorAll("input[type=password]").forEach((input) => {
        input.value = "";
      });
      if (dialog.open) {
        if (typeof dialog.close === "function") dialog.close();
        else dialog.removeAttribute("open");
      }
      dialog.replaceChildren();
      const target = state.dialogReturnFocus;
      state.dialogReturnFocus = null;
      const replacement = target && target.isConnected === false && target.dataset?.backupAction && validId(target.dataset?.backupId)
        ? els.root?.querySelector(`[data-backup-action="${target.dataset.backupAction}"][data-backup-id="${target.dataset.backupId}"]`)
        : null;
      const returnNode = (target && target.isConnected !== false ? target : replacement);
      if (returnNode && typeof returnNode.focus === "function") {
        returnNode.focus();
      } else {
        els.heading?.focus?.();
      }
    }

    function cancelButton(label = "Cancel") {
      const node = button(label, { action: "dialog-cancel", cls: "ghost" });
      node.disabled = false;
      return node;
    }

    function primary(label, action, cls = "") {
      const node = button(label, { action, cls: cls || "" });
      if (!/\bdanger\b/.test(cls)) node.dataset.dialogPrimary = "true";
      return node;
    }

    function describeArtifactLine(artifact) {
      return `${CLASS_SHORT[artifact.backup_class] || "Backup"} backup from ${fmtTime(artifact.created_at)}, ${fmtBytes(artifact.size)}, on ${locationLabel(artifact.location, targets())}.`;
    }

    // ---------------------------------------------------------- editor --

    const POLICY_URL = `${API_ROOT}/policy`;

    function inputFor(id, value, { type = "text", disabled = false, placeholder } = {}) {
      const input = el("input", { id, type, autocomplete: "off", disabled, placeholder });
      if (type === "checkbox") input.checked = Boolean(value);
      else input.value = value === null || value === undefined ? "" : String(value);
      return input;
    }

    function fieldLabel(id, text, input, note) {
      return el("label", { className: input.type === "checkbox" ? "toggle" : "field", for: id },
        input.type === "checkbox" ? [input, el("span", { text })] : [el("span", { text }), input],
        note ? el("span", { className: "subtle", text: note }) : null);
    }

    function classFieldset(view, backupClass) {
      const entry = view.classes?.[backupClass] || { values: {}, locked: {} };
      const rows = Object.keys(entry.values).map((key) => {
        const id = `backup-edit-${backupClass}-${key}`;
        const lockedBy = entry.locked?.[key];
        const value = entry.values[key];
        const type = typeof value === "boolean" ? "checkbox" : (key === "schedule" ? "text" : "number");
        let input;
        if (key === "archive_format") {
          input = el("select", { id, disabled: Boolean(lockedBy) }, (view.archive_formats || []).map((format) => {
            const option = el("option", { value: format, text: format });
            if (format === value) option.setAttribute("selected", "");
            return option;
          }));
          input.value = value;
        } else {
          input = inputFor(id, value, { type, disabled: Boolean(lockedBy), placeholder: NULLABLE_CLASS_FIELDS.has(key) ? "No limit" : undefined });
        }
        input.dataset.policyClass = backupClass;
        input.dataset.policyKey = key;
        return fieldLabel(id, key === "enabled" ? "Turned on" : humanKey(key), input, lockedBy ? `Set by ${lockedBy} in the environment; change it there.` : "");
      });
      if (!rows.length) {
        return null;
      }
      return el("fieldset", { className: "backup-edit-class" }, el("legend", { text: CLASS_LABELS[backupClass] }), rows);
    }

    function targetFieldset(view, target, index) {
      const locked = Boolean(view.targets_locked_by);
      const values = target.values || {};
      const prefix = `backup-edit-target-${index}`;
      const plain = ["target_id", "label", "enabled", ...view.target_fields.filter((key) => key !== "target_id")];
      const rows = plain.map((key) => {
        const id = `${prefix}-${key}`;
        let input;
        if (key === "provider") {
          input = el("select", { id, disabled: locked }, view.providers.map((provider) => {
            const option = el("option", { value: provider, text: providerLabel(provider) });
            if (provider === (values.provider || "filesystem")) option.setAttribute("selected", "");
            return option;
          }));
          input.value = values.provider || "filesystem";
        } else {
          const type = key === "enabled" || BOOLEAN_TARGET_FIELDS.has(key) ? "checkbox" : (NUMBER_TARGET_FIELDS.has(key) ? "number" : "text");
          input = inputFor(id, key === "enabled" ? values.enabled !== false : values[key], { type, disabled: locked });
        }
        input.dataset.targetIndex = String(index);
        input.dataset.targetKey = key;
        return fieldLabel(id, key === "enabled" ? "Turned on" : humanKey(key), input);
      });
      const secretRows = view.secret_fields.map((name) => {
        const id = `${prefix}-${name}`;
        const pending = target.pendingSecrets?.[name] || {};
        const input = inputFor(id, pending.path || "", { disabled: locked, placeholder: "/run/backup-secrets/..." });
        input.dataset.targetIndex = String(index);
        input.dataset.secretKey = name;
        const clear = inputFor(`${id}-clear`, Boolean(pending.clear), { type: "checkbox", disabled: locked || !target.secrets?.[name]?.configured });
        clear.dataset.targetIndex = String(index);
        clear.dataset.secretClear = name;
        return el("div", { className: "backup-edit-secret", dataset: { secret: name } },
          el("p", {}, el("strong", { text: `${SECRET_LABELS[name] || humanKey(name)}: ` }), el("span", { className: "backup-secret-state", text: secretStateText(target.secrets?.[name]) })),
          fieldLabel(id, "Use this secret file instead (path inside the backup scheduler)", input),
          fieldLabel(`${id}-clear`, "Stop using a secret file here", clear));
      });
      return el("fieldset", { className: "backup-edit-target", dataset: { targetIndex: String(index) } },
        el("legend", { text: scrubText(values.label || values.target_id || `Target ${index + 1}`) }),
        rows,
        el("details", {}, el("summary", { text: "Credentials (secret files)" }),
          el("p", { className: "subtle", text: "Secrets are never shown or sent back. Put the secret in a file under config/backup-secrets on the host (mode 600), then name it here." }),
          secretRows),
        locked ? null : button("Remove this target", { action: "policy-remove-target", id: String(index), cls: "ghost small" }));
    }

    function schedulerSummary() {
      const full = state.data?.classes?.full;
      if (!available() || state.loadError || typeof full?.enabled !== "boolean") {
        return "Scheduler settings unavailable. Reload the backup list to check them.";
      }
      const schedule = full.enabled ? `on: ${full.schedule ? backupModel.describeSchedule(full.schedule, full.tz) : "schedule unknown"}` : "off";
      const names = targets()
        .filter((target) => target.enabled !== false)
        .map((target) => scrubText(target.label || target.id));
      const configured = state.data.passphraseConfigured;
      const passphrase = configured === true ? "configured" : configured === false ? "not configured" : "unknown";
      return `Last scheduler report: Full backups ${schedule}. Active targets: ${names.join(", ") || "none"}. Archive passphrase file: ${passphrase}.`;
    }

    function renderEditor(view) {
      const body = [
        el("p", { className: "action-note", text: schedulerSummary() }),
        el("p", { className: "subtle", text: "These fields show Admin's config.yaml and environment. The scheduler may have different overrides. Saving changes config.yaml, not those overrides." }),
        view.problems?.length ? el("ul", { className: "backup-edit-problems" }, view.problems.map((problem) => el("li", { text: scrubText(problem) }))) : null,
        classFieldset(view, "config"),
        classFieldset(view, "full"),
        el("h3", { text: "Targets" }),
        view.targets_locked_by
          ? el("p", { className: "subtle", text: `Targets are set by ${view.targets_locked_by} in the environment; change them there.` })
          : null,
        el("div", { className: "backup-edit-targets" }, view.targets.map((target, index) => targetFieldset(view, target, index))),
        view.targets_locked_by ? null : button("Add a target", { action: "policy-add-target", cls: "secondary small" }),
      ];
      return body;
    }

    function readEdits(view) {
      const dialog = els.dialog;
      const edits = {
        classes: { config: {}, full: {} },
        targets: view.targets.map((target) => ({ values: {}, secretChanges: {}, original_target_id: target.original_target_id || null })),
      };
      dialog.querySelectorAll("[data-policy-key]").forEach((input) => {
        if (input.disabled) return;
        const key = input.dataset.policyKey;
        let value;
        if (input.type === "checkbox") value = input.checked;
        else if (input.type === "number") value = input.value.trim() === "" ? null : Number(input.value);
        else value = input.value.trim();
        edits.classes[input.dataset.policyClass][key] = value;
      });
      dialog.querySelectorAll("[data-target-key]").forEach((input) => {
        const target = edits.targets[Number(input.dataset.targetIndex)];
        if (!target) return;
        const key = input.dataset.targetKey;
        if (input.type === "checkbox") target.values[key] = input.checked;
        else if (input.type === "number") {
          if (input.value.trim() !== "") target.values[key] = Number(input.value);
        } else if (input.value.trim() !== "") target.values[key] = input.value.trim();
      });
      dialog.querySelectorAll("[data-secret-key]").forEach((input) => {
        const target = edits.targets[Number(input.dataset.targetIndex)];
        if (target && input.value.trim()) target.secretChanges[input.dataset.secretKey] = { path: input.value.trim() };
      });
      dialog.querySelectorAll("[data-secret-clear]").forEach((input) => {
        const target = edits.targets[Number(input.dataset.targetIndex)];
        if (target && input.checked) target.secretChanges[input.dataset.secretClear] = { clear: true };
      });
      return edits;
    }

    async function openPolicyEditor(trigger) {
      openDialog("Backup settings in Admin", [el("p", { className: "subtle", text: "Loading..." })], [cancelButton("Close")], trigger);
      const scope = dialogScope();
      try {
        adoptPolicyView(scope, await deps.fetchJson(POLICY_URL));
      } catch (error) {
        scope.result(`Couldn't load the backup settings: ${errorText(error)}`);
      }
    }

    function showPolicyView(scope, view) {
      const body = scope.body();
      if (!body) return;
      body.replaceChildren(...renderEditor(view).filter(Boolean));
      scope.actions(primary("Save", "policy-save"), cancelButton());
    }

    // The editor's model belongs to the dialog generation that loaded it, the
    // same as its controls (#1199). A reply for a closed or replaced dialog
    // cannot become the model that the open dialog saves.
    function adoptPolicyView(scope, view, { fromServer = true } = {}) {
      if (!scope.live()) return false;
      state.policyView = view;
      state.policyViewGeneration = scope.generation;
      showPolicyView(scope, view);
      if (fromServer) state.policyBaseline = JSON.stringify(readEdits(view));
      return true;
    }

    function ownedPolicyView() {
      const scope = dialogScope();
      const view = state.policyView;
      if (!view || !scope.live() || state.policyViewGeneration !== scope.generation) return null;
      return { scope, view };
    }

    function editorWithTargets(mutate) {
      const owned = ownedPolicyView();
      if (!owned) return;
      const { scope, view } = owned;
      // Keep what was typed: fold the current form back into the view first,
      // class settings as well as targets (#1198). Locked inputs are never
      // read, so environment values stay as the server sent them.
      const edits = readEdits(view);
      const classes = {};
      Object.keys(view.classes || {}).forEach((backupClass) => {
        const entry = view.classes[backupClass] || {};
        classes[backupClass] = { ...entry, values: { ...entry.values, ...edits.classes[backupClass] } };
      });
      const targets = view.targets.map((target, index) => ({
        ...target,
        values: { ...edits.targets[index].values },
        pendingSecrets: { ...edits.targets[index].secretChanges },
      }));
      adoptPolicyView(scope, { ...view, classes, targets: mutate(targets) }, { fromServer: false });
    }

    function addPolicyTarget() {
      editorWithTargets((targets) => [...targets, { values: { provider: "filesystem", enabled: true }, secrets: {} }]);
    }

    function removePolicyTarget(index) {
      editorWithTargets((targets) => targets.filter((_target, position) => position !== Number(index)));
    }

    function savePolicy() {
      const owned = ownedPolicyView();
      if (!owned) return Promise.resolve();
      const { scope, view } = owned;
      const payload = buildPolicyPayload(view, readEdits(view));
      return once("policy-save", async () => {
        scope.result("Saving...");
        try {
          const saved = await deps.fetchJson(POLICY_URL, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload),
          });
          adoptPolicyView(scope, saved);
          scope.result("Saved. Restart the backup scheduler through your deployment, then reload the list to check its settings.");
          setBanner("Backup settings saved. Restart the backup scheduler to apply them.", "success");
        } catch (error) {
          scope.result(error?.status === 409
            ? "config.yaml changed since this editor opened. Close it and open it again."
            : `Not saved: ${errorText(error)}`);
        }
      });
    }

    // --------------------------------------------------------- actions --

    async function showDetails(id, trigger) {
      const artifact = findArtifact(id);
      openDialog("Backup details", [el("p", { className: "subtle", text: "Loading..." })], [cancelButton("Close")], trigger);
      const scope = dialogScope();
      try {
        const payload = await deps.fetchJson(artifactUrl(id));
        const item = payload.artifact && typeof payload.artifact === "object" ? { ...payload.artifact, ...payload } : payload;
        const facts = [
          ["Type", CLASS_LABELS[item.backup_class] || "Unknown"],
          ["Taken", fmtTime(item.created_at)],
          ["Size", fmtBytes(item.size)],
          ["Location", locationLabel(item.location, targets())],
          ["Verified", verifiedDetailText(item)],
          ["State", stateLabel(item)],
          ["App version", item.app_version ? scrubText(item.app_version) : "Unknown"],
          ["Checksum", shortHash(item.sha256) || "Unknown"],
        ];
        if (item.preserved) {
          facts.push(["Kept", [item.preserve_reason, item.preserved_by ? `by ${item.preserved_by}` : ""].filter(Boolean).map(scrubText).join(" ") || "Yes"]);
        }
        const inspection = item.inspection || item.inspect || null;
        if (inspection && typeof inspection === "object") {
          const mode = inspection.encryption_mode || inspection.encryption;
          if (mode) facts.push(["Encryption", mode === "encrypted" ? "Encrypted" : mode === "plaintext" ? "Not encrypted" : scrubText(mode)]);
          else if (typeof inspection.encrypted === "boolean") facts.push(["Encryption", inspection.encrypted ? "Encrypted" : "Not encrypted"]);
          if (inspection.packaging) facts.push(["File format", scrubText(inspection.packaging)]);
          if (inspection.schema_version !== undefined) facts.push(["Format version", scrubText(inspection.schema_version)]);
          if (inspection.app_version) facts.push(["Made by app version", scrubText(inspection.app_version)]);
          const groups = Array.isArray(inspection.groups) ? inspection.groups : Array.isArray(inspection.included_groups) ? inspection.included_groups : [];
          if (groups.length) facts.push(["Contains", groups.map((group) => scrubText(typeof group === "object" ? group.label || group.key : group)).join(", ")]);
        }
        if (item.last_verify && typeof item.last_verify === "object") {
          const verify = lastCheckSummary(item.last_verify);
          facts.push(["Last check", verify.at ? `${verify.text} (${fmtTime(verify.at)})` : verify.text]);
        }
        const body = [
          el("dl", { className: "backup-policy-list" }, facts.map(([term, value]) => [el("dt", { text: term }), el("dd", { text: value })])),
        ];
        const changes = Array.isArray(item.changes) ? item.changes : null;
        if (item.backup_class === "config" || changes) {
          body.push(el("h3", { text: "Changes in this backup" }));
          body.push(changes && changes.length
            ? el("ul", { className: "backup-change-list" }, changes.map((change) => (change.at || change.action || change.subject
              ? el("li", {},
                el("span", { className: "subtle", text: `${fmtTime(change.at)} ` }),
                `${scrubText(change.action || "Changed")}${change.subject ? `: ${scrubText(change.subject)}` : ""}`)
              : el("li", { className: "subtle", text: "A change whose details are no longer kept" }))))
            : el("p", { className: "subtle", text: "No changes recorded." }));
        }
        scope.body()?.replaceChildren(...body);
      } catch (error) {
        scope.result(`Couldn't load details: ${errorText(error)}`);
        if (!artifact) return;
      }
    }

    function verify(id) {
      return once(`verify:${id}`, async () => {
        try {
          const payload = await deps.fetchJson(artifactUrl(id, "/verify"), {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: "{}",
            timeoutMs: LONG_TIMEOUT_MS,
            // A Verify that ran answers HTTP 200 with ok:false; show that result here.
            acceptPartialResult: (result) => Boolean(result?.artifact && typeof result.artifact === "object"),
          });
          // The operation's own result: a copy the catalogue still counts as
          // verified was not read back when the Verify could not reach it.
          const ok = payload?.ok === true;
          const detail = payload?.detail ? `: ${scrubText(payload.detail)}` : "";
          if (!ok && payload?.outcome === "not_read") {
            setBanner(`This Verify could not read the copy, so nothing was checked${detail}. Its earlier status is unchanged.`, "error");
          } else {
            setBanner(ok ? "Backup verified." : `Backup did not verify${detail || "."}`, ok ? "success" : "error");
          }
        } catch (error) {
          setBanner(`Verify failed: ${errorText(error)}`, "error");
        }
        await load({ quiet: true, fresh: true });
      });
    }

    function openPreserve(id, trigger) {
      const artifact = findArtifact(id);
      if (!artifact) return;
      const input = el("input", { id: "backup-preserve-reason", type: "text", maxlength: "200", required: true, autocomplete: "off" });
      openDialog("Keep this backup", [
        el("p", { text: describeArtifactLine(artifact) }),
        el("p", { className: "subtle", text: "Clean up never deletes a kept copy." }),
        el("label", { className: "field", for: "backup-preserve-reason" }, el("span", { text: "Why keep it?" }), input),
      ], [primary("Keep", "preserve-confirm"), cancelButton()], trigger);
      state.dialogArtifactId = id;
    }

    function submitPreserve() {
      const id = state.dialogArtifactId;
      const scope = dialogScope();
      const input = els.dialog?.querySelector("#backup-preserve-reason");
      const reason = String(input?.value || "").trim();
      if (!reason) {
        scope.result("Add a short reason first.");
        input?.focus?.();
        return Promise.resolve();
      }
      return once(`preserve:${id}`, async () => {
        try {
          await deps.fetchJson(artifactUrl(id, "/preserve"), {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ reason }),
          });
          if (scope.live()) closeDialog();
          setBanner("Backup kept.", "success");
          await load({ quiet: true, fresh: true });
        } catch (error) {
          scope.result(`Couldn't keep it: ${errorText(error)}`);
        }
      });
    }

    function openStartOver(trigger) {
      openDialog("Go on without the earlier History?", [
        el("p", { text: "New backups then count as having History, so the usual limits can delete the older backups that hold the earlier History." }),
        el("p", { className: "subtle", text: "To have one for good, close this and choose Keep on it first. Nothing is deleted now." }),
      ], [primary("Start over", "start-over-confirm", "danger"), cancelButton()], trigger);
      els.dialog?.querySelector("[data-backup-action=dialog-cancel]")?.focus?.();
    }

    function startOver() {
      const scope = dialogScope();
      return once("start-over", async () => {
        try {
          await deps.fetchJson("/api/admin/history/start-over", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ confirm: true }),
          });
          if (scope.live()) closeDialog();
          setBanner("History goes on with the new readings.", "success");
        } catch (error) {
          scope.result(`Couldn't start over: ${errorText(error)}`);
          return;
        }
        await load({ quiet: true, fresh: true });
      });
    }

    async function unpreserve(id, trigger) {
      const artifact = findArtifact(id);
      if (!artifact) return;
      const confirmed = await confirmFn(
        `Stop keeping this backup? Clean up may delete it later.\n\n${describeArtifactLine(artifact)}`,
        { title: "Stop keeping this backup?", confirmLabel: "Stop keeping", fallbackFocus: trigger }
      );
      if (!confirmed) return;
      return once(`preserve:${id}`, async () => {
        try {
          await deps.fetchJson(artifactUrl(id, "/preserve"), { method: "DELETE" });
          setBanner("Backup no longer kept.", "success");
        } catch (error) {
          setBanner(`Couldn't change it: ${errorText(error)}`, "error");
        }
        await load({ quiet: true, fresh: true });
      });
    }

    function runNow(backupClass) {
      if (!CLASSES.includes(backupClass)) return Promise.resolve();
      return once(`run:${backupClass}`, async () => {
        try {
          const payload = await deps.fetchJson(`${API_ROOT}/run`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ backup_class: backupClass }),
            timeoutMs: LONG_TIMEOUT_MS,
          });
          setBanner(payload.state === "started"
            ? `${CLASS_SHORT[backupClass]} backup started. This list updates when it finishes.`
            : payload.detail ? scrubText(payload.detail) : `${CLASS_SHORT[backupClass]} backup done.`, "success");
        } catch (error) {
          if (error?.status === 409) {
            setBanner("A backup or clean up is already running. Try again when it finishes.", "info");
          } else {
            setBanner(`Backup failed: ${errorText(error)}`, "error");
          }
        }
        await load({ quiet: true, fresh: true });
      });
    }

    function testTarget(id) {
      return once(`test:${id}`, async () => {
        try {
          const result = await deps.fetchJson(targetUrl(id), {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: "{}",
          });
          const ms = Number(result.duration_ms);
          // #722: FTP compares only the remote size at upload; say so.
          const sizeOnly = result.upload_check === "size"
            ? " Size checked only; Verify re-reads a backup."
            : result.upload_check === "provider_checksum" ? " Provider checksum checked only; Verify re-reads a backup." : "";
          state.targetResults.set(id, result.ok === false
            ? { ok: false, text: `Failed: ${scrubText(result.detail || "no detail")}` }
            : { ok: true, text: `Works${Number.isFinite(ms) ? ` (${ms} ms)` : ""}.${sizeOnly}` });
        } catch (error) {
          state.targetResults.set(id, { ok: false, text: `Failed: ${errorText(error)}` });
        }
      });
    }

    const UNPAUSED_RESTORE_RISK =
      "Admin can't pause the main UI and History here. If they write during the restore, recent readings can be lost or the restore can fail.";

    // Restore reuses the upload path's wording, passphrase header and
    // inspection receipt; only the archive comes from the server, not a file.
    function openRestore(id, trigger) {
      const artifact = findArtifact(id);
      if (!artifact || !isRestorable(artifact)) return;
      const withoutDocker = Boolean(deps.restoreWithoutDocker?.());
      state.dialogArtifactId = id;
      state.restoreInspection = null;
      const pauseControl = withoutDocker
        ? el("p", { className: "subtle action-note", text: "Admin can't pause or check the main UI and History here. You will be asked for one extra confirmation before restoring." })
        : el("div", { className: "toggle-group" },
            el("label", { className: "toggle" }, el("input", { id: "backup-restore-stop", type: "checkbox", checked: true }), el("span", { text: "Pause the main UI and History unless already stopped" })),
            el("label", { className: "toggle" }, el("input", { id: "backup-restore-restart", type: "checkbox", checked: true }), el("span", { text: "Start them again afterwards" })));
      openDialog("Restore from this backup", [
        el("p", { text: describeArtifactLine(artifact) }),
        el("label", { className: "field", for: "backup-restore-passphrase" },
          el("span", { text: "Passphrase" }),
          el("input", { id: "backup-restore-passphrase", type: "password", autocomplete: "off", placeholder: "Only needed for encrypted backups" })),
        el("p", { className: "subtle action-note", text: "The backup is checked first, then you confirm what it replaces. Passphrases keep all spaces." }),
        pauseControl,
      ], [primary("Check backup", "restore-inspect"), cancelButton()], trigger);
      els.dialog?.querySelectorAll("input[type=checkbox]").forEach((box) => {
        box.checked = true;
      });
    }

    function restoreHeaders() {
      const field = els.dialog?.querySelector("#backup-restore-passphrase");
      const value = field?.value;
      return value === undefined || value === null || value === ""
        ? {}
        : { "X-Backup-Passphrase-Base64": deps.encodeUtf8Base64(value) };
    }

    function restoreInspect() {
      const id = state.dialogArtifactId;
      const scope = dialogScope();
      return once(`restore:${id}`, async () => {
        scope.result("Checking the backup...");
        try {
          const inspection = await deps.fetchJson(artifactUrl(id, "/restore/inspect"), {
            method: "POST",
            headers: restoreHeaders(),
            timeoutMs: LONG_TIMEOUT_MS,
          });
          if (!["encrypted", "plaintext"].includes(inspection?.encryption_mode) || !inspection?.inspection_receipt) {
            throw new Error("The backup check did not finish. Try the restore again.");
          }
          if (!scope.live()) return;
          state.restoreInspection = inspection;
          scope.result("");
          const body = scope.body();
          body?.querySelector?.(".backup-restore-confirmation")?.remove?.();
          body?.append(el("p", { className: "backup-restore-confirmation", text: deps.describeBackupRestoreConfirmation(inspection) }));
          const withoutDocker = Boolean(deps.restoreWithoutDocker?.());
          scope.actions(primary("Restore", withoutDocker ? "restore-confirm-unpaused" : "restore-import", "danger"), cancelButton());
        } catch (error) {
          scope.result(`Check failed: ${errorText(error)}`);
        }
      });
    }

    function restoreConfirmUnpaused() {
      const scope = dialogScope();
      if (!state.restoreInspection || !scope.live()) return;
      const body = scope.body();
      body?.querySelector?.(".backup-restore-unpaused-risk")?.remove?.();
      body?.append(el("p", { className: "backup-restore-unpaused-risk", text: UNPAUSED_RESTORE_RISK }));
      const cancel = cancelButton();
      cancel.dataset.dialogInitialFocus = "true";
      scope.actions(button("Restore anyway", { action: "restore-import-unpaused", cls: "danger" }), cancel);
    }

    function restoreImport({ confirmUnpaused = false } = {}) {
      const id = state.dialogArtifactId;
      const scope = dialogScope();
      const inspection = state.restoreInspection;
      if (isPending(`restore:${id}`)) return state.pending.get(`restore:${id}`);
      if (!inspection || !scope.live()) return Promise.resolve();
      return once(`restore:${id}`, async () => {
        if (!scope.live() || state.restoreInspection !== inspection) return;
        const withoutDocker = Boolean(deps.restoreWithoutDocker?.());
        if (withoutDocker && !confirmUnpaused) {
          restoreConfirmUnpaused();
          return;
        }
        // An admitted apply may consume the receipt even if its reply is lost.
        // Never retain it for a retry; the operator must check the backup again.
        state.restoreInspection = null;
        const stopServices = Boolean(els.dialog?.querySelector("#backup-restore-stop")?.checked);
        const restartServices = stopServices && Boolean(els.dialog?.querySelector("#backup-restore-restart")?.checked);
        const query = withoutDocker
          ? "stop_services=false&restart_services=false&confirm_unpaused=true"
          : `stop_services=${String(stopServices)}&restart_services=${String(restartServices)}`;
        scope.result("Restoring...");
        scope.actions(cancelButton("Close"));
        try {
          const payload = await deps.fetchBackupRestore(
            `${artifactUrl(id, "/restore/import")}?${query}`,
            {
              method: "POST",
              headers: {
                ...restoreHeaders(),
                "X-Backup-Expected-Encryption": inspection.encryption_mode,
                "X-Backup-Inspection-Receipt": inspection.inspection_receipt,
              },
              timeoutMs: LONG_TIMEOUT_MS,
            }
          );
          // A decided restore changes global state even if its dialog closed.
          // Only the matching dialog generation owns its result and passphrase.
          if (scope.live()) {
            const outcome = deps.describeMaintenanceOutcome({
              stopped: payload.stopped_containers,
              restarted: payload.restarted_containers,
              failures: payload.restart_failures && typeof payload.restart_failures === "object"
                ? Object.keys(payload.restart_failures).join(",")
                : "",
            });
            const detail = payload.restoreDetail;
            const restoredContents = deps.describeBackupContents ? deps.describeBackupContents(payload) : "";
            const restoredWhat = restoredContents ? ` (${restoredContents})` : "";
            const node = scope.result("");
            if (node) {
              deps.renderMaintenanceResult(node, `Restored${restoredWhat}`, outcome);
              if (detail) node.append(detail);
            }
            setBanner(outcome.ok ? `Backup restored${restoredWhat}.${detail}` : `Backup restored${restoredWhat}, but ${outcome.sentence}${detail}`,
              !outcome.ok ? "error" : payload.history_follow_up ? "warning" : detail ? "info" : "success");
            const passphrase = els.dialog?.querySelector("#backup-restore-passphrase");
            if (passphrase) passphrase.value = "";
          }
          const failureMessage = `Backup restored, but the page could not refresh. Refresh to check the current settings and service status.${payload.restoreDetail}`;
          try {
            await deps.refreshAdminState?.({
              canPublish: scope.live,
              failureMessage,
            });
            await load({ quiet: true, fresh: true });
          } catch (_) {
            if (scope.live()) {
              setBanner(failureMessage, "error");
            }
          }
        } catch (error) {
          const message = scrubText(deps.describeBackupRestoreFailure(error));
          scope.result(message);
          scope.actions(primary("Check backup", "restore-inspect"), cancelButton("Close"));
          if (scope.live()) setBanner(message, error?.outcomeUnknown ? "warning" : "error");
          if (!error?.status || error.outcomeUnknown) return;
          // Docker control may have come or gone; offer what the server accepts now.
          await deps.refreshAdminState?.({ canPublish: scope.live, failureMessage: message });
          if (scope.live() && withoutDocker !== Boolean(deps.restoreWithoutDocker?.())) {
            openRestore(id, state.dialogReturnFocus);
            dialogResult(message);
          }
        }
      });
    }

    // Clean up shows the server's dry-run plan and applies exactly that plan
    // by its token; nothing is deleted that the operator did not see.
    function openCleanup(trigger) {
      if (isPending("cleanup")) return state.pending.get("cleanup");
      state.cleanupPlan = null;
      openDialog("Clean up old backups", [el("p", { className: "subtle", text: "Working out what would be deleted..." })], [cancelButton()], trigger);
      const scope = dialogScope();
      return once("cleanup", async () => {
        try {
          const plan = normalizePlan(await deps.fetchJson(`${API_ROOT}/lifecycle/plan`));
          if (!scope.live()) return;
          state.cleanupPlan = plan;
          const body = scope.body();
          const guardedNote = plan.guarded
            ? el("p", { className: "subtle", text: `${plan.guarded} more ${plan.guarded === 1 ? "is" : "are"} over a limit but kept, because too few newer copies contain everything in ${plan.guarded === 1 ? "it" : "them"}.` })
            : null;
          if (!plan.items.length) {
            body?.replaceChildren(el("p", { text: plan.guarded ? "Nothing to clean up." : "Nothing to clean up. Every copy is within its limits." }), guardedNote || "");
            scope.actions(cancelButton("Close"));
            return;
          }
          if (!plan.token) {
            throw new Error("The plan came back without a token, so it can't be applied safely.");
          }
          body?.replaceChildren(
            el("p", { className: "backup-cleanup-intro", text: `${plan.items.length === 1 ? "This copy" : `These ${plan.items.length} copies`} will be deleted, if newer copies that contain everything in ${plan.items.length === 1 ? "it" : "them"} pass a fresh check. Kept copies are never deleted.` }),
            el("ul", { className: "backup-change-list backup-cleanup-list" }, plan.items.map((item) => {
              const artifact = findArtifact(item.id);
              const what = artifact
                ? `${CLASS_SHORT[artifact.backup_class] || "Backup"} from ${fmtTime(artifact.created_at)} (${fmtBytes(artifact.size)})`
                : "Backup";
              return el("li", { dataset: { artifactId: item.id } },
                `${what} on ${locationLabel(item.location || artifact?.location, targets())}`,
                item.reason ? el("span", { className: "subtle", text: `: ${humanizePlanReason(item.reason)}` }) : null);
            })),
            guardedNote || "");
          scope.actions(primary(`Delete ${plan.items.length}`, "cleanup-apply", "danger"), cancelButton());
        } catch (error) {
          scope.result(`Couldn't work out the plan: ${errorText(error)}`);
        }
      });
    }

    function applyCleanup() {
      const plan = state.cleanupPlan;
      const scope = dialogScope();
      if (!plan || !plan.token) return Promise.resolve();
      // Once an outcome is shown, the plan's introduction must not still promise deletions.
      const planned = plan.items.length;
      const RESULT_TONES = { error: "is-bad", warning: "is-warning" };
      const showResult = (text, bannerTone) => {
        const intro = scope.body()?.querySelector(".backup-cleanup-intro");
        if (intro) {
          intro.textContent = planned === 1
            ? "This copy was in the clean-up plan."
            : `These ${planned} copies were in the clean-up plan.`;
        }
        scope.result(text, RESULT_TONES[bannerTone] || "");
        setBanner(text, bannerTone);
      };
      // The outcome goes directly under the introduction, above the long list.
      const body = scope.body();
      const intro = body?.querySelector(".backup-cleanup-intro");
      const resultLine = els.dialog?.querySelector(".backup-dialog-result");
      if (body && intro && resultLine) {
        const rest = Array.from(body.children).filter((node) => node !== intro && node !== resultLine);
        body.replaceChildren(intro, resultLine, ...rest);
      }
      return once("cleanup", async () => {
        scope.result("Deleting...");
        scope.actions(cancelButton("Close"));
        try {
          const payload = await deps.fetchJson(`${API_ROOT}/lifecycle/apply`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ plan_token: plan.token }),
            timeoutMs: LONG_TIMEOUT_MS,
            // A run that stopped, or that a keeper check refused, answers 200
            // with ok: false and its result; that is a result to show, not a
            // failed request. Anything short of the whole result stays a failure.
            acceptPartialResult: isCleanupResult,
          });
          state.cleanupPlan = null;
          // A result comes only from the scheduler's own answer. Anything else
          // (a named state, or an answer without a result) is no answer.
          if (typeof payload?.state === "string" || !Array.isArray(payload?.deleted)) {
            showResult(CLEANUP_NO_ANSWER, "warning");
            return;
          }
          const count = (value) => (Array.isArray(value) ? value.length : 0);
          const deleted = count(payload.deleted) + count(payload.already_missing);
          // ok: false is the scheduler saying the run did not complete, whatever the lists hold.
          const stopped = Boolean(payload.failed) || count(payload.not_attempted) > 0 || payload.complete === false || payload.ok === false;
          const failedDetail = payload.failed?.error || payload.error;
          const summary = stopped
            ? `Clean up stopped after ${deleted} of ${deleted + count(payload.not_attempted) + (payload.failed ? 1 : 0)}${failedDetail ? `: ${scrubText(failedDetail)}` : "."}`
            : `Deleted ${deleted} ${deleted === 1 ? "copy" : "copies"}.`;
          // #1188: kept copies that failed their check, and deletions the rule no longer allowed.
          const downgraded = count(payload.downgraded);
          const skipped = count(payload.kept_after_replan);
          const one = downgraded === 1;
          const notes = [];
          if (downgraded) {
            // "N of the copies it kept", so the count cannot read as a tally of kept copies.
            notes.push(`${downgraded} of the copies it kept failed the size and SHA-256 check and ${one ? "was" : "were"} marked unverified.`);
          }
          if (skipped) {
            notes.push(`${skipped} planned ${skipped === 1 ? "deletion was" : "deletions were"} not carried out, because ${skipped === 1 ? "that copy is still needed or was" : "those copies are still needed or were"} not checked this time.`);
          }
          if (downgraded) {
            // Verify re-reads a copy and marks it verified again when it matches;
            // a new backup adds a good copy, after which older ones fall due again.
            notes.push(skipped
              ? `Run Verify on the ${one ? "copy" : "copies"} marked unverified: if ${one ? "it passes" : "they pass"}, clean up again; if not, back up again to replace ${one ? "it" : "them"}.`
              : `Run Verify on the ${one ? "copy" : "copies"} marked unverified, or back up again to replace ${one ? "it" : "them"}.`);
          }
          const text = [summary, ...notes].join(" ");
          showResult(text, stopped || notes.length ? "error" : "success");
        } catch (error) {
          state.cleanupPlan = null;
          if (error?.status === 503 && error?.cleanupState === "cleanup_not_sent") {
            showResult(CLEANUP_NOT_STARTED, "info");
            return;
          }
          // The page's own timer ran out, or the request went out and the
          // transport could not tell what happened (no answer, a broken
          // connection, a 5xx or 408): no answer, never "failed".
          if (error?.timedOut || error?.adminOutcome === "unknown") {
            showResult(CLEANUP_NO_ANSWER, "warning");
            return;
          }
          const busy = error?.status === 409 && /already in progress/i.test(String(error?.message || ""));
          const text = busy
            ? CLEANUP_BUSY
            : error?.status === 409
              ? "The list changed since this plan was made, so nothing was deleted. Open Clean up again."
              : `Clean up failed: ${errorText(error)} Some copies may already be gone; the list has been reloaded.`;
          showResult(text, busy ? "info" : "error");
        }
        await load({ quiet: true, fresh: true });
      });
    }

    // -------------------------------------------------------- binding --

    function handleClick(event) {
      const target = event.target?.closest?.("[data-backup-action]");
      if (!target || target.disabled) return;
      const action = target.dataset.backupAction;
      const id = target.dataset.backupId || "";
      switch (action) {
        case "download":
          return; // plain link; the browser streams the file
        case "details":
          void showDetails(id, target);
          break;
        case "verify":
          void verify(id);
          break;
        case "preserve":
          openPreserve(id, target);
          break;
        case "unpreserve":
          void unpreserve(id, target);
          break;
        case "restore":
          openRestore(id, target);
          break;
        case "start-over":
          openStartOver(target);
          break;
        case "start-over-confirm":
          void startOver();
          break;
        case "run":
          void runNow(target.dataset.backupClass);
          break;
        case "test-target":
          void testTarget(id);
          break;
        case "preserve-confirm":
          void submitPreserve();
          break;
        case "restore-inspect":
          void restoreInspect();
          break;
        case "restore-confirm-unpaused":
          restoreConfirmUnpaused();
          break;
        case "restore-import":
          void restoreImport();
          break;
        case "restore-import-unpaused":
          void restoreImport({ confirmUnpaused: true });
          break;
        case "cleanup-apply":
          void applyCleanup();
          break;
        case "dialog-cancel":
          closeDialog();
          break;
        case "policy-add-target":
          addPolicyTarget();
          break;
        case "policy-remove-target":
          removePolicyTarget(id);
          break;
        case "policy-save":
          void savePolicy();
          break;
        default:
          return;
      }
      event.preventDefault?.();
    }

    function bind() {
      // The dialog sits inside the section, so its clicks bubble to this one listener.
      els.root?.addEventListener("click", handleClick);
      // Escape (the dialog's native cancel) must also restore focus.
      els.dialog?.addEventListener("cancel", (event) => {
        event.preventDefault?.();
        closeDialog();
      });
      els.dialog?.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && event.target?.id === "backup-preserve-reason") {
          event.preventDefault?.();
          void submitPreserve();
        }
      });
      els.refreshButton?.addEventListener("click", () => void load());
      els.cleanupButton?.addEventListener("click", (event) => void openCleanup(event.currentTarget || els.cleanupButton));
      els.editButton?.addEventListener("click", (event) => void openPolicyEditor(event.currentTarget || els.editButton));
    }

    return {
      bind,
      load,
      render,
      state,
      hasUnsavedChanges() {
        const editor = ownedPolicyView();
        return editor && JSON.stringify(readEdits(editor.view)) !== state.policyBaseline;
      },
      // exposed for tests
      actions: { verify, runNow, testTarget, unpreserve, openPreserve, submitPreserve, openRestore, restoreInspect, restoreConfirmUnpaused, restoreImport, openCleanup, applyCleanup, showDetails, closeDialog, openPolicyEditor, savePolicy, addPolicyTarget, removePolicyTarget },
    };
  }

  return { createBackupLibrary, model };
});
