(function () {
  // The profile and layout model is admin_profile_model.js, which the page loads first.
  const {
    firstBayNumber, shiftLayoutNumbers, describeHighestBay, describeBaysOutsideView,
    countSlots, buildRectangularProfileLayout, serializeProfileLayoutText, parseProfileLayoutText,
    layoutsEqual, detectGeneratedLayoutOrdering, buildProfileRows, normalizeProfilePreviewRows,
    normalizeProfilePreviewRowGroups, inferProfilePreviewDriveScale, buildProfilePreviewGeometry,
    splitProfilePreviewRowIntoGroups, profilePreviewBreakpoints, profilePreviewFlatGroupedTemplate,
    slugify, splitDelimitedLines, buildSequentialLayout, storageViewKindLabel,
    serializeDelimitedLines, normalizeSlotLabelMap, ALLOWED_M2_SIZES, normalizeSlotSizeMap,
    parseSlotLabelsText, serializeSlotLabelsText, parseSlotSizesText, serializeSlotSizesText,
  } = globalThis.AdminProfileModel;

  const bootstrap = window.ADMIN_BOOTSTRAP || {};
  const PRESERVE_SECRET_SENTINEL = "__TRUENAS_JBOD_KEEP_EXISTING_VALUE__";
  const UNPAUSED_RESTORE_NOTE =
    "Admin can't pause or check the main UI and History here. Restore stays available with an extra confirmation.";
  const UNPAUSED_RESTORE_RISK =
    "Admin can't pause the main UI and History here. If they write during the restore, recent readings can be lost or the restore can fail.";
  const state = {
    admin: bootstrap.admin || {},
    appVersion: bootstrap.app_version || "",
    releaseStatus: bootstrap.release_status || {},
    systems: Array.isArray(bootstrap.systems) ? bootstrap.systems : [],
    defaultSystemId: bootstrap.default_system_id || null,
    profiles: Array.isArray(bootstrap.profiles) ? bootstrap.profiles : [],
    siteFirstBay: Number(bootstrap.layout_slot_number_base) || 0,
    // The layout Load put in the editor; empty while the selected card's applies.
    profileBuilderSourceId: "",
    // First bay number of the numbers in the layout editor. Only Load and the
    // person change it; null until then, while the selected card's one applies.
    profileBuilderFirstBay: null,
    profileBuilderFirstBayTyped: false,
    configurationWarnings: Array.isArray(bootstrap.configuration_warnings) ? bootstrap.configuration_warnings : [],
    storageViewTemplates: Array.isArray(bootstrap.storage_view_templates) ? bootstrap.storage_view_templates : [],
    platformDefaults: bootstrap.setup_platform_defaults || {},
    sshKeys: Array.isArray(bootstrap.ssh_keys) ? bootstrap.ssh_keys : [],
    sshKeyWarnings: bootstrap.ssh_key_warnings || [],
    esxiHostPrep: bootstrap.esxi_host_prep || { temp_dir: "", staged_packages: [] },
    runtime: bootstrap.runtime || { available: false, detail: null, containers: [] },
    get restoreWithoutDocker() {
      return !this.runtime?.available || this.runtime.can_pause_writers === false;
    },
    runtimeBehavior: bootstrap.runtime_behavior || { fields: [] },
    backupDefaults: bootstrap.backup_defaults || {},
    selectedBackupPaths: Array.isArray(bootstrap.backup_defaults?.included_paths)
      ? [...bootstrap.backup_defaults.included_paths]
      : [],
    selectedDebugPaths: Array.isArray(bootstrap.backup_defaults?.debug_included_paths)
      ? [...bootstrap.backup_defaults.debug_included_paths]
      : [],
    backupManualEncrypt: true,
    backupLastPlainPackaging:
      bootstrap.backup_defaults && bootstrap.backup_defaults.packaging !== "7z"
        ? bootstrap.backup_defaults.packaging
        : "tar.zst",
    backupForced7z: false,
    debugManualEncrypt: false,
    debugLastPlainPackaging:
      bootstrap.backup_defaults && bootstrap.backup_defaults.debug_packaging !== "7z"
        ? bootstrap.backup_defaults.debug_packaging
        : "tar.zst",
    debugForced7z: false,
    tlsInspection: null,
    tlsTrustStatus: {
      level: "untrusted",
      label: "Untrusted",
      detail: "No saved TLS certificate bundle has been validated for this host yet.",
    },
    storageViews: [],
    // False once the user deletes the generated views; see #953.
    autoStorageViews: true,
    viewOrder: [],
    automaticViewOrder: null,
    automaticViewOrderSystemId: null,
    storageViewCandidates: [],
    storageViewCandidatesLoading: false,
    storageViewCandidatesSystemId: null,
    storageViewCandidatesTargetSystemId: null,
    storageViewCandidatesScope: null,
    storageViewCandidatesRequestScope: null,
    storageViewCandidatesError: null,
    liveEnclosures: [],
    liveEnclosuresLoading: false,
    liveEnclosuresSystemId: null,
    liveEnclosuresError: null,
    currentAdminView: normalizeAdminView(new URLSearchParams(window.location.search).get("view")),
    loadedBuilderProfileId: "",
    selectedStorageViewId: "",
    selectedProfileId: "",
    selectedExistingSystemId:
      (Array.isArray(bootstrap.systems) && bootstrap.systems.find((system) => system.id === bootstrap.default_system_id)?.id)
      || (Array.isArray(bootstrap.systems) && bootstrap.systems[0]?.id)
      || "",
    loadedSystemId: null,
    setupEditorGeneration: 0,
    setupDraftRevision: 0,
    sshCommandsAutoPlatform: null,
    sshUserAutoPlatform: null,
    sshUserEdited: false,
    sshKeysLoading: false,
    selectedEsxiHostPrepToken:
      (Array.isArray(bootstrap.esxi_host_prep?.staged_packages) && bootstrap.esxi_host_prep.staged_packages[0]?.token)
      || "",
    operationPromises: {},
    runtimeBehaviorSaving: false,
    refreshPromise: null,
    refreshQueued: null,
    refreshQueuedOptions: null,
    bannerRevision: 0,
    runtimeActionPromises: new Map(),
    runtimeActionControllers: new Map(),
    countdownTimerId: null,
    sessionStopped: false,
    sessionBannerPhase: null,
    sudoersPreviewTimerId: null,
    sudoersPreviewRequestSeq: 0,
    liveEnclosuresRequestSeq: 0,
    storageViewCandidatesRequestSeq: 0,
    storageViewRenderFrameId: null,
    storageViewRenderFull: false,
    haNodes: [],
    haNodesLoading: false,
    orphanedHistory: [],
    orphanedHistoryLoading: false,
    orphanedHistoryCounting: false,
    orphanedHistoryRetry: null,
    orphanedHistoryPromise: null,
    orphanedHistoryQueued: null,
    selectedHistoryAdoptSourceId: "",
    selectedHistoryAdoptTargetId:
      (Array.isArray(bootstrap.systems) && bootstrap.systems.find((system) => system.id === bootstrap.default_system_id)?.id)
      || (Array.isArray(bootstrap.systems) && bootstrap.systems[0]?.id)
      || "",
  };

  const elements = {
    banner: document.getElementById("admin-status-banner"),
    originNotice: document.getElementById("admin-origin-notice"),
    sessionBanner: document.getElementById("admin-session-banner"),
    configurationWarnings: document.getElementById("admin-configuration-warnings"),
    configurationWarningList: document.getElementById("admin-configuration-warning-list"),
    refreshStateButton: document.getElementById("refresh-state-button"),
    adminOriginLink: document.getElementById("admin-origin-link"),
    adminViewButtons: Array.from(document.querySelectorAll("[data-admin-view-button]")),
    adminViewPanels: Array.from(document.querySelectorAll("[data-admin-view-panel]")),
    adminViewSwitches: Array.from(document.querySelectorAll("[data-admin-view-switch]")),
    countdown: document.getElementById("admin-countdown"),
    systemCount: document.getElementById("admin-system-count"),
    profileCount: document.getElementById("admin-profile-count"),
    appVersion: document.getElementById("admin-app-version"),
    releaseNote: document.getElementById("admin-release-note"),
    runtimeDetail: document.getElementById("runtime-detail"),
    runtimeCards: document.getElementById("runtime-cards"),
    runtimeBehaviorDetail: document.getElementById("runtime-behavior-detail"),
    runtimeBehaviorFields: document.getElementById("runtime-behavior-fields"),
    runtimeBehaviorSaveButton: document.getElementById("runtime-behavior-save-button"),
    runtimeBehaviorDiscardButton: document.getElementById("runtime-behavior-discard-button"),
    runtimeBehaviorResult: document.getElementById("runtime-behavior-result"),
    backupPathList: document.getElementById("backup-path-list"),
    backupPathSummary: document.getElementById("backup-path-summary"),
    debugPathList: document.getElementById("debug-path-list"),
    debugPathSummary: document.getElementById("debug-path-summary"),
    backupPackaging: document.getElementById("backup-packaging"),
    backupEncryptToggle: document.getElementById("backup-encrypt-toggle"),
    backupExportPassphrase: document.getElementById("backup-export-passphrase"),
    backupExportStopToggle: document.getElementById("backup-export-stop-toggle"),
    backupExportRestartToggle: document.getElementById("backup-export-restart-toggle"),
    backupExportButton: document.getElementById("backup-export-button"),
    backupExportResult: document.getElementById("backup-export-result"),
    debugPackaging: document.getElementById("debug-packaging"),
    debugScrubSecretsToggle: document.getElementById("debug-scrub-secrets-toggle"),
    debugScrubIdentifiersToggle: document.getElementById("debug-scrub-identifiers-toggle"),
    debugEncryptToggle: document.getElementById("debug-encrypt-toggle"),
    debugExportPassphrase: document.getElementById("debug-export-passphrase"),
    debugExportStopToggle: document.getElementById("debug-export-stop-toggle"),
    debugExportRestartToggle: document.getElementById("debug-export-restart-toggle"),
    debugExportButton: document.getElementById("debug-export-button"),
    debugExportResult: document.getElementById("debug-export-result"),
    backupImportPauseControls: document.getElementById("backup-import-pause-controls"),
    backupImportNote: document.getElementById("backup-import-note"),
    backupLibraryRestoreNote: document.getElementById("backup-library-restore-note"),
    backupUnpausedRestoreDialog: document.getElementById("backup-unpaused-restore-dialog"),
    backupUnpausedRestoreTitle: document.getElementById("backup-unpaused-restore-title"),
    backupUnpausedRestoreRisk: document.getElementById("backup-unpaused-restore-risk"),
    backupUnpausedRestoreConfirm: document.getElementById("backup-unpaused-restore-confirm"),
    backupUnpausedRestoreCancel: document.getElementById("backup-unpaused-restore-cancel"),
    backupImportFile: document.getElementById("backup-import-file"),
    backupImportPickButton: document.getElementById("backup-import-pick-button"),
    backupImportFileLabel: document.getElementById("backup-import-file-label"),
    backupImportPassphrase: document.getElementById("backup-import-passphrase"),
    backupImportStopToggle: document.getElementById("backup-import-stop-toggle"),
    backupImportRestartToggle: document.getElementById("backup-import-restart-toggle"),
    backupImportButton: document.getElementById("backup-import-button"),
    backupImportResult: document.getElementById("backup-import-result"),
    historyPurgeOrphanedButton: document.getElementById("history-purge-orphaned-button"),
    historyPurgeOrphanedResult: document.getElementById("history-purge-orphaned-result"),
    historyAdoptSourceSelect: document.getElementById("history-adopt-source-select"),
    historyAdoptTargetSelect: document.getElementById("history-adopt-target-select"),
    historyAdoptButton: document.getElementById("history-adopt-button"),
    historyAdoptResult: document.getElementById("history-adopt-result"),
    setupSystemLabel: document.getElementById("setup-system-label"),
    setupSystemId: document.getElementById("setup-system-id"),
    setupPlatform: document.getElementById("setup-platform"),
    setupProxmoxToken: document.getElementById("setup-proxmox-token-id"),
    setupProxmoxPin: document.getElementById("setup-proxmox-pin"),
    setupProfile: document.getElementById("setup-profile"),
    setupMakeDefault: document.getElementById("setup-make-default"),
    setupPlatformHelp: document.getElementById("setup-platform-help"),
    setupPinStatus: document.getElementById("setup-pin-status"),
    setupPlatformRequirements: document.getElementById("setup-platform-requirements"),
    setupTruenasHost: document.getElementById("setup-truenas-host"),
    setupVerifySsl: document.getElementById("setup-verify-ssl"),
    setupVerifySslHelp: document.getElementById("setup-verify-ssl-help"),
    setupTlsCaBundlePath: document.getElementById("setup-tls-ca-bundle-path"),
    setupTlsServerName: document.getElementById("setup-tls-server-name"),
    setupTlsServerNameHelp: document.getElementById("setup-tls-server-name-help"),
    setupTlsServerNameSuggestions: document.getElementById("setup-tls-server-name-suggestions"),
    setupEnclosureFilter: document.getElementById("setup-enclosure-filter"),
    setupApiKey: document.getElementById("setup-api-key"),
    setupApiUser: document.getElementById("setup-api-user"),
    setupApiPassword: document.getElementById("setup-api-password"),
    setupApiSecretReentryNote: document.getElementById("setup-api-secret-reentry-note"),
    setupBmcEnabled: document.getElementById("setup-bmc-enabled"),
    setupBmcHost: document.getElementById("setup-bmc-host"),
    setupBmcUsername: document.getElementById("setup-bmc-username"),
    setupBmcPassword: document.getElementById("setup-bmc-password"),
    setupBmcVerifySsl: document.getElementById("setup-bmc-verify-ssl"),
    setupBmcTimeoutSeconds: document.getElementById("setup-bmc-timeout-seconds"),
    setupBmcHelp: document.getElementById("setup-bmc-help"),
    setupInspectTlsButton: document.getElementById("setup-inspect-tls-button"),
    setupTrustRemoteTlsButton: document.getElementById("setup-trust-remote-tls-button"),
    setupAddPinnedTlsButton: document.getElementById("setup-add-pinned-tls-button"),
    setupTlsTrustPill: document.getElementById("setup-tls-trust-pill"),
    setupTlsTrustDetail: document.getElementById("setup-tls-trust-detail"),
    setupTlsInspectionMeta: document.getElementById("setup-tls-inspection-meta"),
    setupTlsInspectionResult: document.getElementById("setup-tls-inspection-result"),
    setupTlsLeafDetails: document.getElementById("setup-tls-leaf-details"),
    setupTlsCaFile: document.getElementById("setup-tls-ca-file"),
    setupTlsCaPickButton: document.getElementById("setup-tls-ca-pick-button"),
    setupTlsCaFileLabel: document.getElementById("setup-tls-ca-file-label"),
    setupTlsImportCaButton: document.getElementById("setup-tls-import-ca-button"),
    setupTlsImportResult: document.getElementById("setup-tls-import-result"),
    setupSshEnabled: document.getElementById("setup-ssh-enabled"),
    setupSshHostLabel: document.getElementById("setup-ssh-host-label"),
    setupSshHost: document.getElementById("setup-ssh-host"),
    setupSshHostBmcWarning: document.getElementById("setup-ssh-host-bmc-warning"),
    setupSshHostHelp: document.getElementById("setup-ssh-host-help"),
    setupHaToggle: document.getElementById("setup-ha-toggle"),
    setupHaEnabled: document.getElementById("setup-ha-enabled"),
    setupHaPanel: document.getElementById("setup-ha-panel"),
    setupDiscoverHaNodesButton: document.getElementById("setup-discover-ha-nodes-button"),
    setupHaNodesResult: document.getElementById("setup-ha-nodes-result"),
    setupSshUser: document.getElementById("setup-ssh-user"),
    setupSshPort: document.getElementById("setup-ssh-port"),
    setupSshKeyMode: document.getElementById("setup-ssh-key-mode"),
    setupSshKeyPath: document.getElementById("setup-ssh-key-path"),
    setupSshExistingKey: document.getElementById("setup-ssh-existing-key"),
    setupPlatformKeyBadge: document.getElementById("setup-platform-key-badge"),
    setupRefreshKeysButton: document.getElementById("setup-refresh-keys-button"),
    setupGenerateKeyName: document.getElementById("setup-generate-key-name"),
    setupGenerateKeyButton: document.getElementById("setup-generate-key-button"),
    setupReuseKeyPanel: document.getElementById("setup-reuse-key-panel"),
    setupGenerateKeyPanel: document.getElementById("setup-generate-key-panel"),
    setupManualKeyPanel: document.getElementById("setup-manual-key-panel"),
    setupSshPassword: document.getElementById("setup-ssh-password"),
    setupSshSudoPasswordField: document.getElementById("setup-ssh-sudo-password-field"),
    setupSshSudoPassword: document.getElementById("setup-ssh-sudo-password"),
    setupSshStrictHostKey: document.getElementById("setup-ssh-strict-host-key"),
    setupBootstrapPanel: document.getElementById("setup-bootstrap-panel"),
    setupBootstrapCopy: document.getElementById("setup-bootstrap-copy"),
    setupBootstrapEnabled: document.getElementById("setup-bootstrap-enabled"),
    setupBootstrapFields: document.getElementById("setup-bootstrap-fields"),
    setupBootstrapHost: document.getElementById("setup-bootstrap-host"),
    setupBootstrapUser: document.getElementById("setup-bootstrap-user"),
    setupBootstrapPassword: document.getElementById("setup-bootstrap-password"),
    setupBootstrapKeyPath: document.getElementById("setup-bootstrap-key-path"),
    setupBootstrapServiceHome: document.getElementById("setup-bootstrap-service-home"),
    setupBootstrapServiceHomeField: document.getElementById("setup-bootstrap-service-home-field"),
    setupBootstrapInstallSudo: document.getElementById("setup-bootstrap-install-sudo"),
    setupBootstrapCleanup: document.getElementById("setup-bootstrap-cleanup"),
    setupBootstrapCleanupHint: document.getElementById("setup-bootstrap-cleanup-hint"),
    setupBootstrapKeyProblem: document.getElementById("setup-bootstrap-key-problem"),
    setupBootstrapCleanupField: document.getElementById("setup-bootstrap-cleanup-field"),
    setupBootstrapAllowWrites: document.getElementById("setup-bootstrap-allow-writes"),
    setupBootstrapWriteNote: document.getElementById("setup-bootstrap-write-note"),
    setupTrustHostKey: document.getElementById("setup-trust-host-key"),
    setupReplaceHostKey: document.getElementById("setup-replace-host-key"),
    setupPreflightButton: document.getElementById("setup-preflight-button"),
    setupPreflightResult: document.getElementById("setup-preflight-result"),
    setupBootstrapButton: document.getElementById("setup-bootstrap-button"),
    setupBootstrapResult: document.getElementById("setup-bootstrap-result"),
    setupBootstrapSudoersName: document.getElementById("setup-bootstrap-sudoers-name"),
    setupBootstrapSudoersDetail: document.getElementById("setup-bootstrap-sudoers-detail"),
    setupBootstrapSudoersPreview: document.getElementById("setup-bootstrap-sudoers-preview"),
    setupBootstrapSudoersPanel: document.getElementById("setup-bootstrap-sudoers-panel"),
    setupEsxiHostPrepPanel: document.getElementById("setup-esxi-host-prep-panel"),
    setupEsxiHostPrepCopy: document.getElementById("setup-esxi-host-prep-copy"),
    setupEsxiHostPrepTempDir: document.getElementById("setup-esxi-host-prep-temp-dir"),
    setupEsxiHostPrepFile: document.getElementById("setup-esxi-host-prep-file"),
    setupEsxiHostPrepPickButton: document.getElementById("setup-esxi-host-prep-pick-button"),
    setupEsxiHostPrepFileLabel: document.getElementById("setup-esxi-host-prep-file-label"),
    setupEsxiHostPrepUploadButton: document.getElementById("setup-esxi-host-prep-upload-button"),
    setupEsxiHostPrepPackageSelect: document.getElementById("setup-esxi-host-prep-package-select"),
    setupEsxiHostPrepInstallButton: document.getElementById("setup-esxi-host-prep-install-button"),
    setupEsxiHostPrepResult: document.getElementById("setup-esxi-host-prep-result"),
    setupEsxiHostPrepDetail: document.getElementById("setup-esxi-host-prep-detail"),
    setupEsxiHostPrepOutcome: document.getElementById("setup-esxi-host-prep-outcome"),
    setupSshCommands: document.getElementById("setup-ssh-commands"),
    setupSshCommandsNote: document.getElementById("setup-ssh-commands-note"),
    setupLoadRecommendedButton: document.getElementById("setup-load-recommended-button"),
    setupStorageViewTemplate: document.getElementById("setup-storage-view-template"),
    setupStorageViewAddButton: document.getElementById("setup-storage-view-add-button"),
    setupStorageViewHelp: document.getElementById("setup-storage-view-help"),
    setupStorageViewCount: document.getElementById("setup-storage-view-count"),
    setupStorageViewList: document.getElementById("setup-storage-view-list"),
    setupViewOrderList: document.getElementById("setup-view-order-list"),
    setupViewOrderStatus: document.getElementById("setup-view-order-status"),
    setupViewOrderResetButton: document.getElementById("setup-view-order-reset-button"),
    setupStorageViewTemplateBadge: document.getElementById("setup-storage-view-template-badge"),
    setupStorageViewEmpty: document.getElementById("setup-storage-view-empty"),
    setupStorageViewEditor: document.getElementById("setup-storage-view-editor"),
    setupStorageViewLabel: document.getElementById("setup-storage-view-label"),
    setupStorageViewId: document.getElementById("setup-storage-view-id"),
    setupStorageViewTemplateSelect: document.getElementById("setup-storage-view-template-select"),
    setupStorageViewProfile: document.getElementById("setup-storage-view-profile"),
    setupStorageViewBindingMode: document.getElementById("setup-storage-view-binding-mode"),
    setupStorageViewTargetSystem: document.getElementById("setup-storage-view-target-system"),
    setupStorageViewOrder: document.getElementById("setup-storage-view-order"),
    setupStorageViewEnabled: document.getElementById("setup-storage-view-enabled"),
    setupStorageViewShowMain: document.getElementById("setup-storage-view-show-main"),
    setupStorageViewCollapsed: document.getElementById("setup-storage-view-collapsed"),
    setupStorageViewEnclosureIds: document.getElementById("setup-storage-view-enclosure-ids"),
    setupStorageViewPoolNames: document.getElementById("setup-storage-view-pool-names"),
    setupStorageViewSerials: document.getElementById("setup-storage-view-serials"),
    setupStorageViewPcieAddresses: document.getElementById("setup-storage-view-pcie-addresses"),
    setupStorageViewDeviceNames: document.getElementById("setup-storage-view-device-names"),
    setupStorageViewSlotLabels: document.getElementById("setup-storage-view-slot-labels"),
    setupStorageViewSlotSizes: document.getElementById("setup-storage-view-slot-sizes"),
    setupStorageViewBaysNote: document.getElementById("setup-storage-view-bays-note"),
    setupStorageViewCandidatesRefreshButton: document.getElementById("setup-storage-view-candidates-refresh-button"),
    setupStorageViewCandidatesAddAllButton: document.getElementById("setup-storage-view-candidates-add-all-button"),
    setupStorageViewCandidatesHelp: document.getElementById("setup-storage-view-candidates-help"),
    setupStorageViewCandidatesList: document.getElementById("setup-storage-view-candidates-list"),
    setupStorageViewMoveUpButton: document.getElementById("setup-storage-view-move-up-button"),
    setupStorageViewMoveDownButton: document.getElementById("setup-storage-view-move-down-button"),
    setupStorageViewDuplicateButton: document.getElementById("setup-storage-view-duplicate-button"),
    setupStorageViewRemoveButton: document.getElementById("setup-storage-view-remove-button"),
    setupStorageViewEditorHelp: document.getElementById("setup-storage-view-editor-help"),
    setupStorageViewKindBadge: document.getElementById("setup-storage-view-kind-badge"),
    setupStorageViewPreviewSummary: document.getElementById("setup-storage-view-preview-summary"),
    setupStorageViewPreviewGrid: document.getElementById("setup-storage-view-preview-grid"),
    setupStorageViewPreviewMeta: document.getElementById("setup-storage-view-preview-meta"),
    setupPanel: document.querySelector(".setup-panel"),
    setupCreateButton: document.getElementById("setup-create-button"),
    setupCreateDemoButton: document.getElementById("setup-create-demo-button"),
    setupResult: document.getElementById("setup-result"),
    existingSystemSelect: document.getElementById("existing-system-select"),
    existingSystemDeleteButton: document.getElementById("existing-system-delete-button"),
    existingSystemDeleteHistoryToggle: document.getElementById("existing-system-delete-history-toggle"),
    existingSystemDeleteHistoryLabel: document.getElementById("existing-system-delete-history-label"),
    existingSystemResetButton: document.getElementById("existing-system-reset-button"),
    existingSystemHelp: document.getElementById("existing-system-help"),
    existingSystemSummary: document.getElementById("existing-system-summary"),
    currentDefaultSystem: document.getElementById("current-default-system"),
    currentSystemsList: document.getElementById("current-systems-list"),
    profilePreviewBadge: document.getElementById("profile-preview-badge"),
    profilePreviewSummary: document.getElementById("profile-preview-summary"),
    profilePreviewGrid: document.getElementById("profile-preview-grid"),
    profilePreviewMeta: document.getElementById("profile-preview-meta"),
    profileCatalogCount: document.getElementById("profile-catalog-count"),
    profileCatalog: document.getElementById("profile-catalog"),
    profileBuilderBadge: document.getElementById("profile-builder-badge"),
    profileBuilderLoadButton: document.getElementById("profile-builder-load-button"),
    profileBuilderResetButton: document.getElementById("profile-builder-reset-button"),
    profileBuilderSaveButton: document.getElementById("profile-builder-save-button"),
    profileBuilderDeleteButton: document.getElementById("profile-builder-delete-button"),
    profileBuilderId: document.getElementById("profile-builder-id"),
    profileBuilderLabel: document.getElementById("profile-builder-label"),
    profileBuilderEyebrow: document.getElementById("profile-builder-eyebrow"),
    profileBuilderSummary: document.getElementById("profile-builder-summary"),
    profileBuilderPanelTitle: document.getElementById("profile-builder-panel-title"),
    profileBuilderEdgeLabel: document.getElementById("profile-builder-edge-label"),
    profileBuilderFaceStyle: document.getElementById("profile-builder-face-style"),
    profileBuilderLatchEdge: document.getElementById("profile-builder-latch-edge"),
    profileBuilderBaySize: document.getElementById("profile-builder-bay-size"),
    profileBuilderRows: document.getElementById("profile-builder-rows"),
    profileBuilderColumns: document.getElementById("profile-builder-columns"),
    profileBuilderSlotCount: document.getElementById("profile-builder-slot-count"),
    profileBuilderOrdering: document.getElementById("profile-builder-ordering"),
    profileBuilderFirstBay: document.getElementById("profile-builder-slot-number-base"),
    profileBuilderRowGroups: document.getElementById("profile-builder-row-groups"),
    profileBuilderLayoutEditor: document.getElementById("profile-builder-layout-editor"),
    profileBuilderLayoutText: document.getElementById("profile-builder-layout-text"),
    profileBuilderLayoutNote: document.getElementById("profile-builder-layout-note"),
    profileBuilderResult: document.getElementById("profile-builder-result"),
    profileBuilderPreviewBadge: document.getElementById("profile-builder-preview-badge"),
    profileBuilderPreviewSummary: document.getElementById("profile-builder-preview-summary"),
    profileBuilderPreviewGrid: document.getElementById("profile-builder-preview-grid"),
    profileBuilderPreviewMeta: document.getElementById("profile-builder-preview-meta"),
    setupSshKeyHelp: document.getElementById("setup-ssh-key-help"),
    setupSshKeyWarnings: document.getElementById("setup-ssh-key-warnings"),
  };

  function escapeHtml(value) {
    return String(value ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function setBanner(message, tone = "info") {
    state.bannerRevision = (state.bannerRevision || 0) + 1;
    if (!elements.banner) {
      return;
    }
    elements.banner.textContent = message;
    elements.banner.classList.remove("is-error", "is-success", "is-warning");
    if (tone === "error") {
      elements.banner.classList.add("is-error");
    } else if (tone === "success") {
      elements.banner.classList.add("is-success");
    } else if (tone === "warning") {
      elements.banner.classList.add("is-warning");
    }
  }

  function renderConfigurationWarnings() {
    if (!elements.configurationWarnings || !elements.configurationWarningList) {
      return;
    }
    const warnings = Array.isArray(state.configurationWarnings) ? state.configurationWarnings : [];
    elements.configurationWarningList.replaceChildren();
    warnings.forEach((warning) => {
      const item = document.createElement("li");
      item.textContent = String(warning?.message || "Unknown enclosure profile reference.");
      elements.configurationWarningList.appendChild(item);
    });
    elements.configurationWarnings.classList.toggle("hidden", warnings.length === 0);
  }

  function defaultTlsTrustDetail({
    bundlePath = "",
    host = "",
    serverName = "",
    verifySsl = Boolean(elements.setupVerifySsl?.checked),
  } = {}) {
    const normalizedBundlePath = String(bundlePath || "").trim();
    const normalizedHost = String(host || collectTlsTargetHost() || "").trim();
    const normalizedServerName = String(serverName || collectTlsServerName() || "").trim();
    if (!verifySsl) {
      return "TLS verification is off for this saved connection, so the saved remote certificate is not being enforced yet.";
    }
    if (normalizedBundlePath && normalizedHost && normalizedServerName) {
      return `Saved bundle ${normalizedBundlePath} has not been validated for ${normalizedHost} while verifying the certificate as ${normalizedServerName} yet.`;
    }
    if (normalizedBundlePath && normalizedHost) {
      return `Saved bundle ${normalizedBundlePath} has not been validated against ${normalizedHost} yet.`;
    }
    if (normalizedBundlePath) {
      return `Saved bundle ${normalizedBundlePath} has not been validated for this host yet.`;
    }
    return "No saved TLS certificate bundle has been validated for this host yet.";
  }

  function buildTlsValidationSuggestion(validation = null) {
    const detail = String(validation?.detail || "").trim();
    if (!detail) {
      return "";
    }
    if (!/mismatch|not valid for/i.test(detail)) {
      return detail;
    }
    if (collectTlsServerName()) {
      return detail;
    }
    const suggestions = suggestedTlsServerNames();
    if (!suggestions.length) {
      return detail;
    }
    if (suggestions.length === 1) {
      return `${detail} Try TLS Verify Hostname: ${suggestions[0]}.`;
    }
    return `${detail} Try TLS Verify Hostname with one of the inspected DNS names: ${suggestions.join(", ")}.`;
  }

  function setTlsTrustStatus({
    level = "untrusted",
    label = level === "trusted" ? "Trusted" : "Untrusted",
    detail = "",
  } = {}) {
    state.tlsTrustStatus = { level, label, detail };
    renderTlsTrustStatus();
  }

  // #954: the bundle check depends on the host, bundle and verify-as name, so a
  // remembered result only applies while those three fields are unchanged.
  function currentTlsSettingsKey() {
    return JSON.stringify([
      String(collectTlsTargetHost() || "").trim(),
      String(elements.setupTlsCaBundlePath?.value || "").trim(),
      String(collectTlsServerName() || "").trim(),
    ]);
  }

  function savedSystemTlsSettingsKey(system) {
    return JSON.stringify([
      String(system?.truenas_host || "").trim(),
      String(system?.tls_ca_bundle_path || "").trim(),
      String(system?.tls_server_name || "").trim(),
    ]);
  }

  function syncTlsTrustStatus(validation = null) {
    const bundlePath = elements.setupTlsCaBundlePath?.value?.trim() || "";
    const host = collectTlsTargetHost() || "";
    const serverName = collectTlsServerName() || "";
    if (validation) {
      state.lastTlsValidation = { key: currentTlsSettingsKey(), validation };
    } else if (
      elements.setupVerifySsl?.checked
      && state.lastTlsValidation
      && state.lastTlsValidation.key === currentTlsSettingsKey()
    ) {
      validation = state.lastTlsValidation.validation;
    }
    if (validation && validation.validated) {
      setTlsTrustStatus({
        level: "trusted",
        label: "Trusted",
        detail:
          validation.detail
          || `Verified TLS certificate checks for ${validation.host || host || "this host"} using ${validation.bundle_path || bundlePath || "the saved bundle"}.`,
      });
      return true;
    }

    setTlsTrustStatus({
      level: "untrusted",
      label: "Untrusted",
      detail:
        buildTlsValidationSuggestion(validation)
        || defaultTlsTrustDetail({
          bundlePath: validation?.bundle_path || bundlePath,
          host: validation?.host || host,
          serverName: validation?.server_hostname || serverName,
        }),
    });
    return false;
  }

  // #954: re-check a loaded system's saved bundle so the status shows the real
  // failure (expired, name mismatch, unreachable) instead of "not validated yet".
  // Bounded: no request when verification is off or no bundle is saved.
  async function refreshSavedTlsTrustStatus(system) {
    const sequence = (state.tlsSavedStatusSeq || 0) + 1;
    state.tlsSavedStatusSeq = sequence;
    state.lastTlsValidation = null;
    const bundlePath = String(system?.tls_ca_bundle_path || "").trim();
    if (!system?.id || !system.verify_ssl || !bundlePath) {
      return;
    }
    const key = savedSystemTlsSettingsKey(system);
    if (key !== currentTlsSettingsKey()) {
      return;
    }
    const current = () => state.tlsSavedStatusSeq === sequence
      && state.loadedSystemId === system.id
      && currentTlsSettingsKey() === key;
    setTlsTrustStatus({
      level: "untrusted",
      label: "Checking",
      detail: `Checking the saved bundle ${bundlePath} against ${system.truenas_host || "this host"}...`,
    });
    let payload;
    try {
      payload = await fetchJson(`/api/admin/tls/saved-status?system_id=${encodeURIComponent(system.id)}`);
    } catch (error) {
      if (current()) {
        setTlsTrustStatus({
          level: "untrusted",
          label: "Untrusted",
          detail: `The saved bundle could not be re-checked: ${error.message || error}`,
        });
      }
      return;
    }
    if (!current()) {
      return;
    }
    if (payload?.validation) {
      state.lastTlsValidation = { key, validation: payload.validation };
    }
    syncTlsTrustStatus();
  }

  function formatLocalTimestamp(value) {
    if (!value) {
      return "-";
    }
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
      return String(value);
    }
    return date.toLocaleString();
  }

  function safeHttpUrl(value) {
    const rawValue = String(value || "").trim();
    if (!/^https?:\/\//i.test(rawValue)) {
      return "";
    }
    let parsed;
    try {
      parsed = new URL(rawValue);
    } catch (error) {
      return "";
    }
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") {
      return "";
    }
    return parsed.href;
  }

  function formatBytes(value) {
    const size = Number(value);
    if (!Number.isFinite(size) || size < 0) {
      return "n/a";
    }
    if (size < 1024) {
      return `${size} B`;
    }
    const units = ["KiB", "MiB", "GiB", "TiB"];
    let scaled = size;
    let unitIndex = -1;
    while (scaled >= 1024 && unitIndex < units.length - 1) {
      scaled /= 1024;
      unitIndex += 1;
    }
    return `${scaled.toFixed(scaled >= 10 || unitIndex === 0 ? 1 : 2)} ${units[Math.max(unitIndex, 0)]}`;
  }

  function renderTlsTrustStatus() {
    if (!elements.setupTlsTrustPill || !elements.setupTlsTrustDetail) {
      return;
    }
    const trustStatus = state.tlsTrustStatus || {};
    const level = trustStatus.level === "trusted" ? "trusted" : "untrusted";
    const label = trustStatus.label || (level === "trusted" ? "Trusted" : "Untrusted");

    elements.setupTlsTrustPill.textContent = label;
    elements.setupTlsTrustPill.className = `tls-trust-pill is-${level}`;
    elements.setupTlsTrustDetail.textContent = trustStatus.detail || defaultTlsTrustDetail();
  }

  const SESSION_WARNING_MS = 5 * 60 * 1000;
  const ADMIN_START_COMMAND = "docker compose up -d enclosure-admin";

  function sessionRemainingMs() {
    if (!state.admin.expires_at) {
      return null;
    }
    const expiresAt = new Date(state.admin.expires_at).getTime();
    if (Number.isNaN(expiresAt)) {
      return null;
    }
    return expiresAt - Date.now();
  }

  function formatClockTime(value) {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
      return "";
    }
    return date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }

  function formatCountdown() {
    const remainingMs = sessionRemainingMs();
    if (remainingMs === null) {
      return "Stays running";
    }
    if (remainingMs <= 0) {
      // The browser clock cannot know the sidecar stopped; say only that the
      // deadline passed, and leave the recovery step to the server's state.
      return "Auto-stop time reached";
    }
    const totalSeconds = Math.floor(remainingMs / 1000);
    const hours = Math.floor(totalSeconds / 3600);
    const minutes = Math.floor((totalSeconds % 3600) / 60);
    const seconds = totalSeconds % 60;
    const remaining = hours > 0
      ? `${hours}h ${String(minutes).padStart(2, "0")}m ${String(seconds).padStart(2, "0")}s`
      : `${minutes}m ${String(seconds).padStart(2, "0")}s`;
    const clock = formatClockTime(state.admin.expires_at);
    return clock ? `Auto-stops in ${remaining} (${clock})` : `Auto-stops in ${remaining}`;
  }

  function describeAutoStopDuration() {
    const seconds = Number(state.admin.auto_stop_seconds);
    if (!Number.isFinite(seconds) || seconds <= 0) {
      return "";
    }
    if (seconds % 3600 === 0) {
      const hours = seconds / 3600;
      return hours === 1 ? "1 hour" : `${hours} hours`;
    }
    const minutes = Math.max(1, Math.round(seconds / 60));
    return minutes === 1 ? "1 minute" : `${minutes} minutes`;
  }

  function markAdminStopped() {
    if (state.sessionStopped) {
      return;
    }
    state.sessionStopped = true;
    if (state.countdownTimerId) {
      window.clearInterval(state.countdownTimerId);
      state.countdownTimerId = null;
    }
    if (elements.countdown) {
      elements.countdown.textContent = "Stopped";
    }
    if (elements.sessionBanner) {
      if (state.runtime?.mode === "kubernetes") {
        elements.sessionBanner.textContent = "Admin stopped. Kubernetes normally restarts it. Reload this page in a moment.";
      } else {
        const command = document.createElement("code");
        command.textContent = ADMIN_START_COMMAND;
        const duration = describeAutoStopDuration();
        elements.sessionBanner.replaceChildren(
          `Admin has stopped${duration ? ` (it stops itself after ${duration})` : ""}. To start it again run `,
          command,
          ", then reload this page."
        );
      }
      elements.sessionBanner.classList.remove("hidden", "is-warning");
      elements.sessionBanner.classList.add("is-error");
    }
    document.querySelectorAll("button:not(.admin-view-button)").forEach((button) => {
      button.disabled = true;
    });
    // A reply that lands after the stop can still render buttons from its own
    // rules (cards, result offers, scans). Lock each one as it appears (#823).
    if (typeof MutationObserver === "function" && document.body) {
      new MutationObserver(() => lockActionsIfStopped()).observe(document.body, {
        childList: true,
        subtree: true,
        attributes: true,
        attributeFilter: ["disabled"],
      });
    }
  }

  function lockActionsIfStopped() {
    // Renders re-enable buttons from their own rules; once admin has stopped, keep every action locked.
    if (!state.sessionStopped) {
      return;
    }
    document.querySelectorAll("button:not(.admin-view-button)").forEach((button) => {
      // Only write enabled buttons, so the stopped-page observer does not wake itself.
      if (!button.disabled) {
        button.disabled = true;
      }
    });
  }

  function syncSessionBanner() {
    if (!elements.sessionBanner || state.sessionStopped) {
      return;
    }
    const remainingMs = sessionRemainingMs();
    if (remainingMs !== null && remainingMs <= 0) {
      // The browser clock alone cannot prove the sidecar stopped (#418): say the
      // deadline passed and keep the page usable until a request actually fails.
      if (state.runtime?.mode === "kubernetes") {
        elements.sessionBanner.textContent = "The auto-stop time has passed. Kubernetes normally restarts Admin. If saving stops working, reload in a moment.";
      } else {
        const command = document.createElement("code");
        command.textContent = ADMIN_START_COMMAND;
        elements.sessionBanner.replaceChildren(
          "The auto-stop time has passed. If saving stops working, run ",
          command,
          ", then reload this page."
        );
      }
      elements.sessionBanner.classList.remove("hidden", "is-error");
      elements.sessionBanner.classList.add("is-warning");
      return;
    }
    if (remainingMs === null || remainingMs > SESSION_WARNING_MS) {
      elements.sessionBanner.classList.add("hidden");
      return;
    }
    const minutes = Math.max(1, Math.ceil(remainingMs / 60000));
    elements.sessionBanner.textContent =
      `This admin session stops in ${minutes} ${minutes === 1 ? "minute" : "minutes"}. Save your work.`;
    elements.sessionBanner.classList.remove("hidden", "is-error");
    elements.sessionBanner.classList.add("is-warning");
  }

  async function fetchOrReportStopped(url, options) {
    try {
      return await fetchWithTimeout(url, options);
    } catch (error) {
      if (error?.name === "TypeError") {
        const remainingMs = sessionRemainingMs();
        if (remainingMs !== null && remainingMs <= 0) markAdminStopped();
      }
      throw error;
    }
  }

  // The words come from the server's offline/stopped state, never from the
  // browser clock, so the page never invents a shutdown it cannot observe.
  function describeOfflineRecovery(recovery) {
    if (!recovery || recovery.expired !== true) {
      return "";
    }
    return [String(recovery.summary || ""), String(recovery.next_step || "")]
      .map((part) => part.trim())
      .filter(Boolean)
      .join(" ");
  }

  function startCountdownTimer() {
    if (state.countdownTimerId) {
      window.clearInterval(state.countdownTimerId);
    }
    updateAdminMeta();
    state.countdownTimerId = window.setInterval(tickCountdown, 1000);
  }

  function tickCountdown() {
    // Only the countdown and the auto-stop banner change between ticks; the rest of the hero is
    // rendered by refreshes. The banner is re-synced only when its wording would change.
    const remainingMs = sessionRemainingMs();
    const bannerPhase = remainingMs === null || remainingMs > SESSION_WARNING_MS
      ? "hidden"
      : remainingMs <= 0 ? "passed" : String(Math.ceil(remainingMs / 60000));
    if (state.sessionBannerPhase !== bannerPhase) {
      state.sessionBannerPhase = bannerPhase;
      syncSessionBanner();
    }
    if (!elements.countdown) {
      return;
    }
    const text = formatCountdown();
    if (elements.countdown.textContent !== text) {
      elements.countdown.textContent = text;
    }
  }

  function updateAdminMeta() {
    if (elements.countdown) {
      elements.countdown.textContent = formatCountdown();
      elements.countdown.title = describeOfflineRecovery(state.admin.offline_recovery);
    }
    syncSessionBanner();
    if (elements.systemCount) {
      elements.systemCount.textContent = String(state.systems.length);
    }
    if (elements.profileCount) {
      elements.profileCount.textContent = String(state.profiles.length);
    }
    if (elements.appVersion) {
      elements.appVersion.textContent = state.appVersion || "unknown";
    }
    if (elements.releaseNote) {
      const releaseStatus = state.releaseStatus || {};
      const summary = String(releaseStatus.summary || "Checking for updates...");
      const latestUrl = safeHttpUrl(releaseStatus.latest_url);
      elements.releaseNote.className = `hero-stat-note is-${releaseStatus.status || "unknown"}`;
      if (latestUrl) {
        const currentChild = elements.releaseNote.firstElementChild;
        const link = currentChild?.tagName === "A" ? currentChild : document.createElement("a");
        link.href = latestUrl;
        link.target = "_blank";
        link.rel = "noopener";
        link.textContent = summary;
        if (link !== currentChild) {
          elements.releaseNote.replaceChildren(link);
        }
      } else if (elements.releaseNote.firstElementChild || elements.releaseNote.textContent !== summary) {
        elements.releaseNote.textContent = summary;
      }
    }
    const configured = String(state.admin?.public_origin || "").trim();
    let configuredOrigin = "";
    try {
      configuredOrigin = configured ? new URL(configured).origin : "";
    } catch (error) {
      configuredOrigin = "";
    }
    const pageOrigin = typeof window !== "undefined" ? String(window.location?.origin || "") : "";
    const showLink = Boolean(configuredOrigin) && configuredOrigin !== pageOrigin;
    if (elements.adminOriginLink) {
      if (showLink) {
        const originUrl = new URL(window.location.pathname || "/", configuredOrigin);
        if (state.currentAdminView !== "operations") {
          originUrl.searchParams.set("view", state.currentAdminView);
        }
        elements.adminOriginLink.href = originUrl.toString();
        elements.adminOriginLink.textContent = `Open at ${configuredOrigin}`;
      }
      elements.adminOriginLink.classList.toggle("hidden", !showLink);
    }
    if (elements.originNotice) {
      const originWarning = String(state.admin?.write_origin_notice || "").trim()
        || (showLink && pageOrigin && pageOrigin !== "null"
          ? `Saving is blocked at ${pageOrigin}. Open Admin at ${configuredOrigin}, or set ADMIN_PUBLIC_ORIGIN=${pageOrigin} and recreate Admin. You can still read this page.`
          : "");
      elements.originNotice.textContent = originWarning;
      elements.originNotice.classList.toggle("hidden", !originWarning);
    }
  }

  function normalizeAdminView(value) {
    return value === "builder" || value === "backups" ? value : "operations";
  }

  function renderAdminView() {
    const activeView = normalizeAdminView(state.currentAdminView);
    elements.adminViewPanels.forEach((panel) => {
      const isActive = panel.dataset.adminViewPanel === activeView;
      panel.classList.toggle("hidden", !isActive);
      panel.classList.toggle("is-active", isActive);
    });
    elements.adminViewButtons.forEach((button) => {
      const isActive = button.dataset.adminViewButton === activeView;
      button.classList.toggle("is-active", isActive);
      button.setAttribute("aria-pressed", isActive ? "true" : "false");
    });
  }

  function setAdminView(view, { updateUrl = true } = {}) {
    const nextView = normalizeAdminView(view);
    const changed = state.currentAdminView !== nextView;
    state.currentAdminView = nextView;
    renderAdminView();
    if (updateUrl) {
      const nextUrl = new URL(window.location.href);
      if (nextView !== "operations") {
        nextUrl.searchParams.set("view", nextView);
      } else {
        nextUrl.searchParams.delete("view");
      }
      window.history[changed ? "pushState" : "replaceState"]({}, "", nextUrl);
    }
    updateAdminMeta();
    if (nextView === "backups") {
      void backupLibrary?.load({ quiet: !changed });
    }
  }

  function bundlePathGroups(bundleType) {
    const groups = Array.isArray(state.backupDefaults?.path_groups) ? state.backupDefaults.path_groups : [];
    return groups.filter((group) => Array.isArray(group.bundle_types) && group.bundle_types.includes(bundleType));
  }

  const bundlePathGroupIndex = { source: null, byKey: new Map() };

  function bundlePathGroupByKey(key) {
    const groups = Array.isArray(state.backupDefaults?.path_groups) ? state.backupDefaults.path_groups : [];
    if (bundlePathGroupIndex.source !== groups) {
      // Index once per path_groups list (backup groups first, then debug) and reuse it
      // until a refresh replaces the list.
      bundlePathGroupIndex.source = groups;
      bundlePathGroupIndex.byKey = new Map();
      bundlePathGroups("backup").concat(bundlePathGroups("debug")).forEach((group) => {
        if (!bundlePathGroupIndex.byKey.has(group.key)) {
          bundlePathGroupIndex.byKey.set(group.key, group);
        }
      });
    }
    return bundlePathGroupIndex.byKey.get(key) || null;
  }

  function selectedBundlePathKeys(bundleType) {
    return bundleType === "debug" ? state.selectedDebugPaths : state.selectedBackupPaths;
  }

  function setSelectedBundlePathKeys(bundleType, nextKeys) {
    if (bundleType === "debug") {
      state.selectedDebugPaths = nextKeys;
      return;
    }
    state.selectedBackupPaths = nextKeys;
  }

  function bundleHasLockedSelection(bundleType) {
    return selectedBundlePathKeys(bundleType).some((key) => Boolean(bundlePathGroupByKey(key)?.sensitive));
  }

  function renderBundlePathList(listElement, bundleType, options = {}) {
    if (!listElement) {
      return;
    }
    const disableSensitive = Boolean(options.disableSensitive);
    const selectedKeys = selectedBundlePathKeys(bundleType);
    const groups = bundlePathGroups(bundleType);
    listElement.innerHTML = groups
      .map((group) => {
        const selected = selectedKeys.includes(group.key);
        const locked = Boolean(group.sensitive);
        const disabled = disableSensitive && locked;
        const detail = group.path || group.archive_root || "";
        return `
          <li>
            <button
              class="path-pill${selected ? " is-selected" : ""}${locked ? " is-locked" : ""}${disabled ? " is-disabled" : ""}"
              type="button"
              data-bundle-type="${escapeHtml(bundleType)}"
              data-path-key="${escapeHtml(group.key)}"
              title="${escapeHtml(detail)}"
              aria-pressed="${selected ? "true" : "false"}"
              ${disabled ? "disabled" : ""}
            >
              <span class="path-pill-state" aria-hidden="true">${selected ? "[x]" : "[ ]"}</span>
              <span class="path-pill-label">${escapeHtml(group.label || group.key)}</span>
              <span class="path-pill-path">${escapeHtml(detail)}</span>
              ${locked ? '<span class="path-pill-lock" aria-hidden="true">&#128274;</span>' : ""}
            </button>
          </li>
        `;
      })
      .join("");
  }

  function renderBundlePathSummary(summaryElement, bundleType, options = {}) {
    if (!summaryElement) {
      return;
    }
    const totalCount = bundlePathGroups(bundleType).length;
    const selectedCount = selectedBundlePathKeys(bundleType).length;
    const disableSensitive = Boolean(options.disableSensitive);
    const lockedCount = bundlePathGroups(bundleType).filter((group) => Boolean(group.sensitive)).length;
    const parts = [`${selectedCount} of ${totalCount} selected.`];
    if (disableSensitive && lockedCount) {
      parts.push(`${lockedCount} locked secret path${lockedCount === 1 ? " is" : "s are"} disabled while secrets scrub is on.`);
    }
    summaryElement.textContent = parts.join(" ");
  }

  function renderBackupPaths() {
    renderBundlePathList(elements.backupPathList, "backup");
    renderBundlePathSummary(elements.backupPathSummary, "backup");
    renderBundlePathList(elements.debugPathList, "debug", {
      disableSensitive: Boolean(elements.debugScrubSecretsToggle?.checked),
    });
    renderBundlePathSummary(elements.debugPathSummary, "debug", {
      disableSensitive: Boolean(elements.debugScrubSecretsToggle?.checked),
    });
  }

  function runtimeStatusClass(container) {
    const lifecycleState = String(container.lifecycle_state || "").toLowerCase();
    if (lifecycleState === "unknown") {
      return "is-unknown";
    }
    if (lifecycleState === "normal" || lifecycleState === "up") {
      return "is-normal";
    }
    if (lifecycleState === "needs_restart" || lifecycleState === "degraded") {
      return "is-needs-restart";
    }
    if (lifecycleState === "down") {
      return "is-down";
    }
    const status = String(container.status || "").toLowerCase();
    if (status === "unavailable") {
      return "is-missing";
    }
    return "is-error";
  }

  function runtimeVersionNoteClass(container) {
    const releaseState = String(container.release_status?.status || "").toLowerCase();
    if (releaseState) {
      return `is-${releaseState}`;
    }
    const syncState = String(container.version_sync_state || "").toLowerCase();
    if (syncState === "out_of_sync") {
      return "is-out-of-sync";
    }
    return "";
  }

  function formatRuntimeMetaValue(value, fallback = "Unavailable") {
    const text = String(value || "").trim();
    return text || fallback;
  }

  function renderRuntimeCards() {
    if (!elements.runtimeCards || !elements.runtimeDetail) {
      return;
    }
    const runtime = state.runtime || {};
    const containers = Array.isArray(runtime.containers) ? runtime.containers : [];
    const managed = state.admin?.config_managed === true;
    const canControl = runtime.available === true && runtime.mode !== "kubernetes" && !managed;
    for (const toggle of [elements.backupExportStopToggle, elements.debugExportStopToggle]) {
      toggle?.closest(".toggle-group")?.classList.toggle("hidden", !canControl);
    }
    let detail;
    if (runtime.mode === "kubernetes") {
      const pod = runtime.pod || {};
      const identity = [
        pod.name && `Pod: ${pod.name}`,
        pod.namespace && `Namespace: ${pod.namespace}`,
        pod.node && `Node: ${pod.node}`,
      ].filter(Boolean).join(" · ");
      detail = "Managed by Kubernetes. Restart or update services through your deployment.";
      if (identity) detail += ` ${identity}`;
    } else if (managed) {
      detail = "This installation is managed outside Admin. Start, stop and restart services where it is managed.";
    } else if (canControl) {
      detail = `Container controls are available.${runtime.version_detail ? ` ${runtime.version_detail}` : ""}`;
    } else {
      const reason = runtime.mode === "docker" && runtime.detail
        ? runtime.detail
        : "Admin could not detect the container runtime. The Docker socket is not mounted or is inaccessible.";
      detail = `${reason} Start, stop and restart are unavailable here.`;
      if (containers.length) detail += " Health checks show which services respond.";
    }
    if (elements.runtimeDetail.textContent !== detail) elements.runtimeDetail.textContent = detail;
    elements.runtimeCards.replaceChildren(...containers.map((container) => renderRuntimeCardElement(container)));
  }

  function createRuntimeActionButton(container, action, label, secondary = false) {
    const button = document.createElement("button");
    button.className = `button${secondary ? " secondary" : ""} small`;
    button.type = "button";
    button.dataset.runtimeAction = action;
    button.dataset.containerKey = String(container.key || "");
    button.textContent = label;
    button.disabled = Boolean(state.sessionStopped) || state.runtimeActionPromises.has(button.dataset.containerKey);
    return button;
  }

  function createRuntimeVersionRow(label, value) {
    const row = document.createElement("div");
    row.className = "runtime-version-row";
    const labelElement = document.createElement("span");
    labelElement.className = "runtime-version-label";
    labelElement.textContent = label;
    const valueElement = document.createElement("span");
    valueElement.className = "runtime-version-value";
    valueElement.textContent = value;
    row.append(labelElement, valueElement);
    return row;
  }

  function renderRuntimeCardElement(container) {
    const card = document.createElement("article");
    card.className = "runtime-card";

    const header = document.createElement("div");
    header.className = "runtime-card-header";
    const headingWrapper = document.createElement("div");
    const title = document.createElement("h3");
    title.className = "runtime-card-title";
    title.textContent = String(container.label || container.name || container.key || "");
    const description = document.createElement("p");
    description.className = "runtime-card-copy";
    description.textContent = String(container.description || "");
    headingWrapper.append(title, description);

    const status = document.createElement("span");
    status.className = "runtime-card-status";
    status.classList.add(runtimeStatusClass(container));
    const lifecycleLabel = String(container.lifecycle_label || container.status_text || container.status || "unknown");
    status.textContent = `${lifecycleLabel}${container.health ? ` / ${String(container.health)}` : ""}`;
    header.append(headingWrapper, status);

    const detail = document.createElement("div");
    detail.className = "subtle";
    detail.textContent = String(container.status_text || "No additional runtime detail is available.");

    const versionGrid = document.createElement("div");
    versionGrid.className = "runtime-version-grid";
    if (!state.runtime?.available || state.runtime?.mode === "kubernetes") {
      const elapsed = Number.isFinite(container.response_ms) ? `${container.response_ms} ms` : "Unavailable";
      versionGrid.append(
        createRuntimeVersionRow("Version", formatRuntimeMetaValue(container.running_version)),
        createRuntimeVersionRow("Response time", elapsed)
      );
      card.append(header, detail, versionGrid);
      return card;
    }

    const nameLine = document.createElement("div");
    nameLine.className = "runtime-card-copy";
    const code = document.createElement("code");
    code.textContent = String(container.name || container.key || "");
    nameLine.appendChild(code);
    versionGrid.append(
      createRuntimeVersionRow("Running", formatRuntimeMetaValue(container.running_version, container.running === false ? "Stopped" : "Unavailable")),
      createRuntimeVersionRow("Latest", formatRuntimeMetaValue(container.latest_version))
    );

    const versionNote = document.createElement("div");
    versionNote.className = "runtime-version-note";
    const versionNoteClass = runtimeVersionNoteClass(container);
    if (versionNoteClass) {
      versionNote.classList.add(versionNoteClass);
    }
    versionNote.textContent = String(container.release_status?.summary || container.version_sync_summary || "").trim();

    const syncNote = document.createElement("div");
    syncNote.className = "runtime-sync-note";
    if (String(container.version_sync_state || "").toLowerCase() === "out_of_sync") {
      syncNote.classList.add("is-out-of-sync");
    }
    syncNote.textContent = String(container.version_sync_summary || "");

    const actionRow = document.createElement("div");
    actionRow.className = "button-row";
    if (container.can_stop) {
      actionRow.appendChild(createRuntimeActionButton(container, "stop", "Stop", true));
    }
    if (container.can_restart) {
      actionRow.appendChild(createRuntimeActionButton(container, "restart", "Restart", true));
    }
    if (container.can_start) {
      actionRow.appendChild(createRuntimeActionButton(container, "start", "Start"));
    }
    if (!actionRow.children.length) {
      const noAction = document.createElement("span");
      noAction.className = "subtle";
      noAction.textContent = "Nothing to do.";
      actionRow.appendChild(noAction);
    }

    card.append(header, nameLine, detail, versionGrid, versionNote, syncNote, actionRow);
    return card;
  }

  function runtimeBehaviorOwnerLabel(field) {
    const labels = state.runtimeBehavior?.owner_labels || {};
    return labels[field?.owner] || field?.owner || "Admin";
  }

  function renderRuntimeBehaviorSettings({ discardDraft = false } = {}) {
    if (!elements.runtimeBehaviorFields || !elements.runtimeBehaviorDetail) {
      return;
    }
    const behavior = state.runtimeBehavior || {};
    const fields = Array.isArray(behavior.fields) ? behavior.fields : [];
    // Preserve the actual DOM nodes, focus and drafts during unrelated refreshes.
    const inputs = Array.from(elements.runtimeBehaviorFields.querySelectorAll("input[data-runtime-behavior-key]"));
    const dirty = inputs.some((input) => {
      const baseline = (state.runtimeBehaviorBaseline || fields).find((field) => field.key === input.dataset.runtimeBehaviorKey);
      return baseline && input.value !== String(baseline.value ?? "");
    }) || Boolean(elements.runtimeBehaviorFields.querySelector?.("[data-remove-address]:checked"));
    if (state.runtimeBehaviorSaving || (dirty && !discardDraft)) return;
    state.runtimeBehaviorBaseline = fields;
    elements.runtimeBehaviorDetail.textContent = behavior.override_file
      ? `Override file: ${behavior.override_file}`
      : "";
    elements.runtimeBehaviorFields.innerHTML = fields
      .map((field) => {
        const key = String(field.key || "");
        const disabled = !field.writable;
        const ownerLabel = runtimeBehaviorOwnerLabel(field);
        const description = String(field.description || "").trim();
        const minimum = Number(field.minimum);
        const maximum = Number(field.maximum);
        // An ignored address shows as blank, so removing it needs its own choice.
        const removable = !disabled && state.configurationWarnings?.some((w) => w.code === "admin_address" && w.key === key);
        const minAttr = Number.isFinite(minimum) ? ` min="${minimum}"` : "";
        const maxAttr = Number.isFinite(maximum) ? ` max="${maximum}"` : "";
        return `
          <label class="field runtime-behavior-field${disabled ? " is-env-owned" : ""}">
            <span class="runtime-behavior-label">
              <span>${escapeHtml(field.label || key)}</span>
              <span class="runtime-behavior-owner">${escapeHtml(ownerLabel)}</span>
            </span>
            <input
              ${field.type === "url" ? 'type="url"' : 'type="number" step="1" inputmode="numeric"'}
              data-runtime-behavior-key="${escapeHtml(key)}"
              value="${escapeHtml(field.value ?? "")}"
              ${minAttr}
              ${maxAttr}
              ${disabled ? "disabled" : ""}
            >
            <small class="runtime-behavior-help">${escapeHtml(description)}</small>
          </label>
          ${removable ? `<label class="toggle"><input type="checkbox" data-remove-address="${escapeHtml(key)}"><span>Remove the saved ${escapeHtml(field.label || key)}</span></label>` : ""}
        `;
      })
      .join("");
    if (elements.runtimeBehaviorSaveButton) {
      elements.runtimeBehaviorSaveButton.disabled = Boolean(state.sessionStopped) || !fields.some((field) => field.writable);
    }
  }

  // An explicit discard is the only path that drops a timing draft; a failed
  // save or an unrelated refresh keeps it (#409).
  function discardRuntimeBehaviorDraft() {
    if (state.runtimeBehaviorSaving) return;
    renderRuntimeBehaviorSettings({ discardDraft: true });
    if (elements.runtimeBehaviorResult) {
      elements.runtimeBehaviorResult.textContent = "Unsaved timing changes discarded.";
    }
  }

  function collectRuntimeBehaviorValues() {
    const values = {};
    elements.runtimeBehaviorFields
      ?.querySelectorAll("input[data-runtime-behavior-key]:not(:disabled)")
      .forEach((input) => {
        const key = input.dataset.runtimeBehaviorKey || "";
        const remove = elements.runtimeBehaviorFields.querySelector?.(`[data-remove-address="${key}"]:checked`);
        // The form can outlive a save, so compare with what was saved last.
        const saved = state.runtimeBehaviorBaseline?.find((field) => field.key === key)?.value ?? input.defaultValue;
        if (key.startsWith("admin.") && input.value === saved && !remove) return;
        values[key] = input.value;
      });
    delete values[""];
    return values;
  }

  async function saveRuntimeBehaviorSettings() {
    if (!elements.runtimeBehaviorSaveButton) {
      return;
    }
    if (state.runtimeBehaviorSaving) return;
    const values = collectRuntimeBehaviorValues();
    state.runtimeBehaviorSaving = true;
    elements.runtimeBehaviorSaveButton.disabled = true;
    if (elements.runtimeBehaviorResult) {
      elements.runtimeBehaviorResult.textContent = "Saving timing...";
    }
    try {
      const payload = await fetchJson("/api/admin/runtime-behavior", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ values }),
      });
      const fields = payload.runtime_behavior?.fields;
      // Match each field to the type in the loaded form, including read-only fields.
      const expectedKeys = new Map((state.runtimeBehavior?.fields || []).map((field) => [field.key, field.type]));
      if (!Array.isArray(fields) || !fields.length || fields.length !== expectedKeys.size
          || new Set(fields.map((field) => field?.key)).size !== expectedKeys.size
          || !fields.every((field) => field && typeof field.key === "string"
            && expectedKeys.has(field.key) && (expectedKeys.get(field.key) === "url"
              ? typeof field.value === "string" : Number.isInteger(field.value))
            && typeof field.writable === "boolean")) {
        throw new Error("Invalid timing save response.");
      }
      state.runtimeBehavior = payload.runtime_behavior;
      if (state.configurationWarnings?.some((w) => w.code === "admin_address")) {
        state.configurationWarnings = state.configurationWarnings.filter((w) => w.code !== "admin_address" || !(w.key in values));
        renderConfigurationWarnings();
      }
      state.runtime = payload.runtime || state.runtime;
      state.runtimeBehaviorBaseline = state.runtimeBehavior.fields;
      state.runtimeBehaviorSaving = false;
      // A saved removal is no draft any more. Edits made during the save still are.
      elements.runtimeBehaviorFields?.querySelectorAll?.("[data-remove-address]:checked").forEach((box) => {
        if (box.dataset.removeAddress in values) box.checked = false;
      });
      renderRuntimeBehaviorSettings();
      renderRuntimeCards();
      const detail = payload.detail || "Timing saved.";
      if (elements.runtimeBehaviorResult) {
        renderSaveResult(elements.runtimeBehaviorResult, detail, payload);
      }
      setBanner(detail, "success");
    } catch (error) {
      const message = [400, 422].includes(error.status)
        ? `Settings rejected: ${error.message} Your changes are still in the form.`
        : "Timing save outcome is unknown. It may already have been saved. Your changes are still in the form; check the saved timing before saving again."
          + (error.requestId || "");
      if (elements.runtimeBehaviorResult) {
        elements.runtimeBehaviorResult.textContent = message;
      }
      setBanner(message, "error");
    } finally {
      state.runtimeBehaviorSaving = false;
      elements.runtimeBehaviorSaveButton.disabled = Boolean(state.sessionStopped);
    }
  }

  function getSystemById(systemId) {
    return state.systems.find((system) => system.id === systemId) || null;
  }

  function savedSecretConfigured(system, configuredKey, legacyKey) {
    return Boolean(system && (system[configuredKey] || system[legacyKey]));
  }

  function setRedactedSecretField(field, configured) {
    if (!field) {
      return;
    }
    field.value = "";
    field.placeholder = savedSecretPlaceholder(configured);
  }

  // Each saved secret: box, saved flag, plain key, name, and whether the form uses it now.
  function secretFields() {
    const platform = currentSetupPlatform();
    const ssh = platform !== "proxmox" && Boolean(elements.setupSshEnabled?.checked);
    const bmc = platform === "ipmi" || (platform !== "proxmox" && Boolean(elements.setupBmcEnabled?.checked));
    return [
      [elements.setupApiKey, "api_key_configured", "api_key", "API key", ["core", "scale"].includes(platform)],
      [elements.setupApiPassword, "api_password_configured", "api_password", "API password", platform === "quantastor"],
      [elements.setupSshPassword, "ssh_password_configured", "ssh_password", "SSH password", ssh],
      [elements.setupSshSudoPassword, "ssh_sudo_password_configured", "ssh_sudo_password", "sudo password", ssh && platformSupportsSavedSudo()],
      [elements.setupBmcPassword, "bmc_password_configured", "bmc_password", "BMC password", bmc],
    ];
  }

  function redactSecretFields(system) {
    secretFields().forEach(([field, configuredKey, legacyKey]) => {
      setRedactedSecretField(field, savedSecretConfigured(system, configuredKey, legacyKey));
    });
  }

  function savedSecretPlaceholder(configured) {
    return configured ? "Saved value retained unless replaced"
      : state.loadedSystemId ? "Not visible to Admin" : "";
  }

  // #954: compare hosts the way the server's credential authority does: scheme
  // and hostname case, the scheme's default port, and a trailing slash do not count.
  function apiEndpointIdentity(value) {
    const text = String(value || "").trim();
    const match = /^(?:([a-z][a-z0-9+.-]*):)?\/\/([^/?#]*)([^?#]*)(\?[^#]*)?(#.*)?$/i.exec(
      text.includes("://") ? text : `//${text}`
    );
    if (!text || !match) {
      return text;
    }
    const scheme = String(match[1] || "").toLowerCase();
    const authority = match[2];
    const at = authority.lastIndexOf("@");
    const userinfo = at >= 0 ? authority.slice(0, at + 1) : "";
    const hostPort = authority.slice(at + 1);
    const portMatch = /^(\[[^\]]*\]|[^:]*)(?::(\d*))?$/.exec(hostPort);
    const hostname = String(portMatch ? portMatch[1] : hostPort).toLowerCase();
    const defaultPort = { http: "80", https: "443" }[scheme] || "";
    const port = portMatch && portMatch[2] ? String(Number(portMatch[2])) : defaultPort;
    return JSON.stringify([scheme, userinfo, hostname, port, match[3].replace(/\/+$/, ""), match[4] || "", match[5] || ""]);
  }

  // Mirrors the server's API credential authority (platform, host, user, TLS
  // settings). Clearing the certificate file or verify-as name is a change too.
  function apiCredentialSettingsChanged(system) {
    if (!system) {
      return false;
    }
    const text = (value) => String(value || "").trim();
    const current = [
      text(elements.setupPlatform?.value || "core").toLowerCase(),
      apiEndpointIdentity(elements.setupTruenasHost?.value),
      text(elements.setupApiUser?.value),
      Boolean(elements.setupVerifySsl?.checked),
      text(elements.setupTlsCaBundlePath?.value),
      text(collectTlsServerName()),
    ];
    const saved = [
      text(system.platform || "core").toLowerCase(),
      apiEndpointIdentity(system.truenas_host),
      text(system.api_user),
      Boolean(system.verify_ssl),
      text(system.tls_ca_bundle_path),
      text(system.tls_server_name),
    ];
    return current.some((value, index) => value !== saved[index]);
  }

  // The server refuses to reuse a saved API key or password once the host, user,
  // or TLS settings change, and any saved secret under a new system ID (#1971).
  // Mark the empty secret fields before Save, not after, and return their names.
  function syncApiSecretReentry() {
    const system = getSystemById(state.loadedSystemId);
    const copying = Boolean(system) && !isEditingLoadedSystem();
    const changed = !copying && apiCredentialSettingsChanged(system);
    const pending = [];
    secretFields().forEach(([field, configuredKey, legacyKey, label, used]) => {
      if (!field) {
        return;
      }
      const saved = savedSecretConfigured(system, configuredKey, legacyKey);
      const wasMarked = field.classList.contains("needs-reentry");
      const unusable = copying ? used : changed && configuredKey.startsWith("api_");
      const needsReentry = Boolean(unusable && saved && !String(field.value || "").trim());
      field.classList.toggle("needs-reentry", needsReentry);
      if (needsReentry) {
        field.setAttribute("aria-invalid", "true");
        field.placeholder = `Enter the ${label} again before saving`;
        pending.push(label);
      } else if (system || wasMarked) {
        field.removeAttribute("aria-invalid");
        field.placeholder = copying && saved ? "" : savedSecretPlaceholder(saved);
      }
    });
    const names = pending.join(", ").replace(/, ([^,]*)$/, " and $1");
    const note = elements.setupApiSecretReentryNote;
    if (note) {
      const reason = copying ? "A new system ID makes a copy" : "You changed the host, user, or TLS settings";
      note.textContent = pending.length
        ? `${reason}, so the saved ${names} can't be reused. Enter ${pending.length === 1 ? "it" : "them"} again before saving.`
        : "";
      note.classList.toggle("hidden", pending.length === 0);
    }
    return copying ? names : "";
  }

  function collectSecretField(field, system, configuredKey, legacyKey, { preserve = false, trim = false } = {}) {
    let value = field?.value || "";
    if (trim) {
      value = value.trim();
    }
    if (preserve && isEditingLoadedSystem() && savedSecretConfigured(system, configuredKey, legacyKey) && !value) {
      return PRESERVE_SECRET_SENTINEL;
    }
    return value || null;
  }

  function renderHistoryMaintenance() {
    const orphanedSystems = Array.isArray(state.orphanedHistory) ? state.orphanedHistory : [];
    const savedSystems = Array.isArray(state.systems) ? state.systems : [];
    const sourceSelect = elements.historyAdoptSourceSelect;
    const targetSelect = elements.historyAdoptTargetSelect;
    const adoptButton = elements.historyAdoptButton;
    const adoptResult = elements.historyAdoptResult;

    if (sourceSelect) {
      sourceSelect.innerHTML = "";
      if (state.orphanedHistoryCounting) {
        sourceSelect.innerHTML = '<option value="">Counting removed-system history...</option>';
      } else if (!orphanedSystems.length) {
        sourceSelect.innerHTML = state.orphanedHistoryError
          ? '<option value="">History scan unavailable</option>'
          : '<option value="">No removed-system history found</option>';
        sourceSelect.value = "";
        state.selectedHistoryAdoptSourceId = "";
      } else {
        const currentSourceId = orphanedSystems.some((item) => item.system_id === state.selectedHistoryAdoptSourceId)
          ? state.selectedHistoryAdoptSourceId
          : orphanedSystems[0].system_id;
        state.selectedHistoryAdoptSourceId = currentSourceId;
        sourceSelect.innerHTML = orphanedSystems.map((item) => {
          const label = item.system_label || item.system_id;
          const totalRows = Number(item.total_rows || 0);
          return `<option value="${escapeHtml(item.system_id)}">${escapeHtml(label)} (${totalRows} rows)</option>`;
        }).join("");
        sourceSelect.value = currentSourceId;
      }
      sourceSelect.disabled = state.orphanedHistoryCounting || state.orphanedHistoryLoading || Boolean(state.historyAdoptPending) || !orphanedSystems.length;
    }

    if (targetSelect) {
      targetSelect.innerHTML = "";
      if (!savedSystems.length) {
        targetSelect.innerHTML = '<option value="">No saved systems available</option>';
        targetSelect.value = "";
        state.selectedHistoryAdoptTargetId = "";
      } else {
        const currentTargetId = savedSystems.some((item) => item.id === state.selectedHistoryAdoptTargetId)
          ? state.selectedHistoryAdoptTargetId
          : (state.defaultSystemId || savedSystems[0].id);
        state.selectedHistoryAdoptTargetId = currentTargetId;
        targetSelect.innerHTML = savedSystems.map((item) => (
          `<option value="${escapeHtml(item.id)}">${escapeHtml(item.label || item.id)}</option>`
        )).join("");
        targetSelect.value = currentTargetId;
      }
      targetSelect.disabled = state.orphanedHistoryLoading || Boolean(state.historyAdoptPending) || !savedSystems.length;
    }

    if (adoptButton) {
      adoptButton.disabled = state.orphanedHistoryCounting || state.orphanedHistoryLoading || Boolean(state.historyAdoptPending)
        || Boolean(state.orphanedHistoryError) || !orphanedSystems.length || !savedSystems.length;
    }
  }

  function currentSetupPlatform() {
    return String(elements.setupPlatform?.value || "core").toLowerCase();
  }

  const BMC_ONLY_BOOTSTRAP_NOTE = "This system is managed through its BMC. No host login is needed.";

  function platformSupportsBootstrap(platform = currentSetupPlatform()) {
    return !["esxi", "ipmi", "proxmox"].includes(String(platform || "").toLowerCase());
  }

  function platformSupportsEsxiHostPrep(platform = currentSetupPlatform()) {
    return String(platform || "").toLowerCase() === "esxi";
  }

  function platformSupportsSavedSudo(platform = currentSetupPlatform()) {
    return !["esxi", "ipmi", "proxmox"].includes(String(platform || "").toLowerCase());
  }

  function setupPlatformUsesSshOnlyHost(platform = currentSetupPlatform()) {
    const normalized = String(platform || "").toLowerCase();
    return normalized === "linux" || normalized === "esxi";
  }

  function setupPlatformUsesBmcOnlyHost(platform = currentSetupPlatform()) {
    return String(platform || "").toLowerCase() === "ipmi";
  }

  function platformRequirements(platform = currentSetupPlatform()) {
    const key = String(platform || "core").toLowerCase();
    const requirements = state.platformDefaults?.[key]?.requirements;
    return requirements && typeof requirements === "object" ? requirements : null;
  }

  function normalizeHaNode(rawNode) {
    const systemId = String(rawNode?.system_id || "").trim();
    const label = String(rawNode?.label || "").trim();
    const host = String(rawNode?.host || "").trim();
    if (!systemId && !label && !host) {
      return null;
    }
    return {
      system_id: systemId || "",
      label: label || "",
      host: host || "",
    };
  }

  function normalizeHaNodes(rawNodes) {
    const seen = new Set();
    return (Array.isArray(rawNodes) ? rawNodes : [])
      .map((node) => normalizeHaNode(node))
      .filter(Boolean)
      .filter((node) => {
        const dedupeKey = node.system_id || node.host
          ? `${node.system_id}::${node.host}`
          : `label::${node.label}`;
        if (seen.has(dedupeKey)) {
          return false;
        }
        seen.add(dedupeKey);
        return true;
      })
      .slice(0, 3);
  }

  const haNodeFieldCache = new Map();

  function haNodeFieldValue(index, kind) {
    // The three HA node rows are static template markup, so look each field up once.
    const cacheKey = `${kind}:${index}`;
    const cached = haNodeFieldCache.get(cacheKey);
    if (cached && cached.isConnected !== false) {
      return cached;
    }
    const field = document.querySelector(`[data-ha-node-${kind}="${index}"]`);
    if (field) {
      haNodeFieldCache.set(cacheKey, field);
    }
    return field;
  }

  function readHaNodesFromInputs() {
    const rows = [0, 1, 2].map((index) => ({
      system_id: haNodeFieldValue(index, "system-id")?.value || "",
      label: haNodeFieldValue(index, "label")?.value || "",
      host: haNodeFieldValue(index, "host")?.value || "",
    }));
    return normalizeHaNodes(rows);
  }

  function currentQuantastorHaNodes() {
    return normalizeHaNodes(state.haNodes);
  }

  function haTargetOptions() {
    return currentQuantastorHaNodes().map((node, index) => ({
      system_id: node.system_id || "",
      label: node.label || node.system_id || node.host || `Node ${index + 1}`,
      host: node.host || "",
    })).filter((node) => node.system_id || node.label || node.host);
  }

  function syncHaNodesFromInputs({ rerenderStorageViews = false } = {}) {
    state.haNodes = readHaNodesFromInputs();
    if (rerenderStorageViews) {
      renderStorageViews();
    }
  }

  function renderQuantastorHaSection() {
    const quantastor = currentSetupPlatform() === "quantastor";
    const haEnabled = quantastor && Boolean(elements.setupHaEnabled?.checked);
    syncSshHostCopy({ quantastor, haEnabled });
    if (elements.setupHaToggle) {
      elements.setupHaToggle.classList.toggle("hidden", !quantastor);
    }
    if (elements.setupHaEnabled) {
      elements.setupHaEnabled.disabled = !quantastor;
    }
    if (elements.setupHaPanel) {
      elements.setupHaPanel.classList.toggle("hidden", !haEnabled);
    }
    const nodes = currentQuantastorHaNodes();
    [0, 1, 2].forEach((index) => {
      const node = nodes[index] || { system_id: "", label: "", host: "" };
      const systemIdField = haNodeFieldValue(index, "system-id");
      const labelField = haNodeFieldValue(index, "label");
      const hostField = haNodeFieldValue(index, "host");
      if (systemIdField && systemIdField.value !== node.system_id) {
        systemIdField.value = node.system_id;
      }
      if (labelField && labelField.value !== node.label) {
        labelField.value = node.label;
      }
      if (hostField && hostField.value !== node.host) {
        hostField.value = node.host;
      }
      [systemIdField, labelField, hostField].forEach((field) => {
        if (field) {
          field.disabled = !haEnabled;
        }
      });
    });
    if (elements.setupDiscoverHaNodesButton) {
      elements.setupDiscoverHaNodesButton.disabled = !haEnabled || state.haNodesLoading;
    }
    if (elements.setupHaNodesResult) {
      if (!quantastor) {
        elements.setupHaNodesResult.textContent = "";
      } else if (!haEnabled) {
        elements.setupHaNodesResult.textContent = "Turn this on if two QuantaStor nodes share the same disk shelf.";
      } else if (state.haNodesLoading) {
        elements.setupHaNodesResult.textContent = "Loading nodes from QuantaStor...";
      } else if (nodes.length) {
        const nodeCount = nodes.length;
        const nodesMissingHosts = nodes.filter((node) => !node.host).length;
        elements.setupHaNodesResult.textContent = nodesMissingHosts
          ? `Loaded ${nodeCount} node${nodeCount === 1 ? "" : "s"}. ${nodesMissingHosts} of them ${nodesMissingHosts === 1 ? "has" : "have"} no address yet. QuantaStor did not report a physical port with a default gateway for ${nodesMissingHosts === 1 ? "it" : "them"}, so type the node's own SSH address, not the shared API address.`
          : `Loaded ${nodeCount} node${nodeCount === 1 ? "" : "s"}.`;
      } else {
        elements.setupHaNodesResult.textContent = "Up to three nodes.";
      }
    }
  }

  function syncSshHostCopy({ quantastor = currentSetupPlatform() === "quantastor", haEnabled = Boolean(elements.setupHaEnabled?.checked) } = {}) {
    const quantastorHa = quantastor && haEnabled;
    if (elements.setupSshHostLabel) {
      elements.setupSshHostLabel.textContent = quantastorHa ? "Fallback SSH Host" : "SSH Host";
    }
    if (elements.setupSshHost) {
      elements.setupSshHost.placeholder = quantastorHa
        ? "Optional; the nodes below are used first"
        : "Defaults to the same host";
    }
    if (elements.setupSshHostHelp) {
      elements.setupSshHostHelp.classList.toggle("hidden", !quantastorHa);
      elements.setupSshHostHelp.textContent = quantastorHa
        ? "With HA on, the app connects to the nodes listed below."
        : "";
    }
  }

  function ensureExistingSystemSelection() {
    const availableIds = state.systems.map((system) => system.id);
    if (state.selectedExistingSystemId && availableIds.includes(state.selectedExistingSystemId)) {
      return;
    }
    if (state.loadedSystemId && availableIds.includes(state.loadedSystemId)) {
      state.selectedExistingSystemId = state.loadedSystemId;
      return;
    }
    if (state.defaultSystemId && availableIds.includes(state.defaultSystemId)) {
      state.selectedExistingSystemId = state.defaultSystemId;
      return;
    }
    state.selectedExistingSystemId = availableIds[0] || "";
  }

  function isEditingLoadedSystem() {
    const currentId = elements.setupSystemId?.value?.trim() || "";
    return Boolean(state.loadedSystemId && currentId === state.loadedSystemId);
  }

  function updateCreateButton() {
    if (!elements.setupCreateButton) {
      return;
    }
    elements.bmcBays?.sync();
    elements.setupCreateButton.textContent = isEditingLoadedSystem()
      ? "Save changes"
      : "Save system";
  }

  function suggestedTlsBundleName() {
    const systemId = elements.setupSystemId?.value?.trim();
    if (systemId) {
      return systemId;
    }
    const systemLabel = elements.setupSystemLabel?.value?.trim();
    if (systemLabel) {
      return systemLabel;
    }
    return suggestedConnectionHost()
      || normalizeConnectionHost(elements.setupTruenasHost?.value)
      || (setupPlatformUsesBmcOnlyHost() ? normalizeConnectionHost(elements.setupBmcHost?.value) : "")
      || "trusted-remote";
  }

  function formatTlsValidityDate(value) {
    const date = new Date(String(value || ""));
    if (Number.isNaN(date.getTime())) {
      return String(value || "an unknown date");
    }
    const pad = (number) => String(number).padStart(2, "0");
    return `${date.getUTCFullYear()}-${pad(date.getUTCMonth() + 1)}-${pad(date.getUTCDate())} `
      + `${pad(date.getUTCHours())}:${pad(date.getUTCMinutes())} UTC`;
  }

  // #954: an expired or not-yet-valid leaf cannot pass verification, so say so
  // before anyone pins it.
  function tlsLeafValidityWarning(leaf) {
    if (leaf?.expired) {
      return `This certificate expired on ${formatTlsValidityDate(leaf.not_valid_after)}. Pinning it won't work. Renew it on the server, then trust the new one.`;
    }
    if (leaf?.not_yet_valid) {
      return `This certificate is not valid until ${formatTlsValidityDate(leaf.not_valid_before)}. Pinning it won't work yet. Check the server's clock or certificate dates, then trust it again.`;
    }
    return "";
  }

  function clearTlsInspection() {
    state.tlsInspection = null;
    if (elements.setupTlsInspectionResult) {
      elements.setupTlsInspectionResult.textContent = "Shows the certificate the server sends so you can compare its fingerprint before trusting it.";
    }
  }

  function renderTlsInspection() {
    if (!elements.setupTlsInspectionMeta || !elements.setupTlsLeafDetails || !elements.setupTlsInspectionResult) {
      return;
    }
    const inspection = state.tlsInspection;
    if (!inspection || !inspection.leaf) {
      elements.setupTlsInspectionMeta.innerHTML = "";
      elements.setupTlsLeafDetails.textContent = "No certificate inspected yet.";
      return;
    }

    const leaf = inspection.leaf;
    const metaChips = [
      inspection.host ? `Target: ${inspection.host}` : null,
      inspection.connect_host && inspection.connect_host !== inspection.server_hostname ? `Connect: ${inspection.connect_host}` : null,
      inspection.server_hostname && inspection.server_hostname !== inspection.connect_host ? `TLS verify as: ${inspection.server_hostname}` : null,
      leaf.is_ca ? "Leaf marked CA" : "Leaf marked end-entity",
      inspection.certificate_count ? `Chain length: ${inspection.certificate_count}` : null,
    ].filter(Boolean);
    const formatWrappedValue = (value, separatorPattern = /,\s*/g) => {
      const text = String(value || "").trim();
      if (!text) {
        return '<span class="tls-value-block">-</span>';
      }
      const parts = text.split(separatorPattern).map((item) => item.trim()).filter(Boolean);
      if (!parts.length) {
        return `<span class="tls-value-block">${escapeHtml(text)}</span>`;
      }
      return `<span class="tls-value-block">${parts.map((item) => escapeHtml(item)).join("<wbr>, ")}</span>`;
    };
    const formatFingerprintValue = (value) => {
      const text = String(value || "").trim();
      if (!text) {
        return '<code class="tls-fingerprint">-</code>';
      }
      if (text.includes(":")) {
        return `<code class="tls-fingerprint">${text.split(":").map((item) => escapeHtml(item)).join(":<wbr>")}</code>`;
      }
      const chunks = text.match(/.{1,8}/g) || [text];
      return `<code class="tls-fingerprint">${chunks.map((item) => escapeHtml(item)).join("<wbr>")}</code>`;
    };
    const formatListValue = (items) => {
      const values = Array.isArray(items) ? items.filter(Boolean) : [];
      if (!values.length) {
        return '<span class="tls-value-block">-</span>';
      }
      return `<span class="tls-value-block">${values.map((item) => escapeHtml(String(item))).join("<br>")}</span>`;
    };
    elements.setupTlsInspectionMeta.innerHTML = metaChips
      .map((item) => `<span class="meta-chip">${escapeHtml(item)}</span>`)
      .join("");
    const validityWarning = tlsLeafValidityWarning(leaf);
    elements.setupTlsLeafDetails.innerHTML = [
      validityWarning
        ? `<div class="tls-validity-warning" role="alert"><strong>Warning</strong><span class="tls-value-block">${escapeHtml(validityWarning)}</span></div>`
        : "",
      `<div><strong>Subject</strong>${formatWrappedValue(leaf.subject)}</div>`,
      `<div><strong>Issuer</strong>${formatWrappedValue(leaf.issuer)}</div>`,
      `<div><strong>SHA-256</strong>${formatFingerprintValue(leaf.sha256_fingerprint)}</div>`,
      `<div><strong>SHA-1</strong>${formatFingerprintValue(leaf.sha1_fingerprint)}</div>`,
      `<div><strong>SPKI SHA-256</strong>${formatFingerprintValue(leaf.spki_sha256)}</div>`,
      `<div><strong>Valid From</strong><span class="tls-value-block">${escapeHtml(leaf.not_valid_before || "-")}</span></div>`,
      `<div><strong>Valid Until</strong><span class="tls-value-block">${escapeHtml(leaf.not_valid_after || "-")}</span></div>`,
      `<div><strong>SAN DNS</strong>${formatListValue(leaf.san_dns)}</div>`,
      `<div><strong>SAN IP</strong>${formatListValue(leaf.san_ip)}</div>`,
    ].join("");
  }

  function syncTlsServerNameHelp() {
    if (!elements.setupTlsServerNameHelp) {
      return;
    }
    const host = collectTlsTargetHost();
    const serverName = collectTlsServerName();
    const suggestions = suggestedTlsServerNames();
    if (serverName) {
      elements.setupTlsServerNameHelp.textContent = host
        ? `Connections will still go to ${host}, but certificate validation and SNI will use ${serverName}.`
        : `Certificate validation and SNI will use ${serverName} when this system connects over TLS.`;
      return;
    }
    if (suggestions.length) {
      elements.setupTlsServerNameHelp.textContent = `Use this when the host stays on an IP or alternate address but the certificate is issued to a DNS name. Inspected DNS names: ${suggestions.join(", ")}.`;
      return;
    }
    elements.setupTlsServerNameHelp.textContent = "Use this when you connect to an IP or alternate address, but the certificate is issued to a DNS name.";
  }

  function renderTlsServerNameSuggestions() {
    if (!elements.setupTlsServerNameSuggestions) {
      return;
    }
    const suggestions = suggestedTlsServerNames();
    if (!suggestions.length) {
      elements.setupTlsServerNameSuggestions.innerHTML = "";
      return;
    }
    const activeValue = collectTlsServerName();
    const chips = suggestions.map((value) => {
      const selected = activeValue && value.toLowerCase() === activeValue.toLowerCase();
      return `<button class="button secondary small tls-server-name-chip" type="button" data-tls-server-name="${escapeHtml(value)}">${selected ? "Using" : "Use"} ${escapeHtml(value)}</button>`;
    });
    elements.setupTlsServerNameSuggestions.innerHTML = [
      '<span class="tls-server-name-suggestion-label">Inspected names:</span>',
      ...chips,
    ].join("");
  }

  function syncVerifySslHelp() {
    const saved = getSystemById(state.loadedSystemId);
    const pinned = draftPinsLeaf();
    const inspected = Boolean(state.tlsInspection?.leaf?.sha256_fingerprint);
    if (elements.setupPinStatus) {
      elements.setupPinStatus.textContent = saved?.tls_pin_leaf
        ? (pinned ? "Certificate pinning is on. Only certificates in the pin file are accepted. Use Show certificate to replace it or add another controller."
          : "Certificate pinning is on now. Saving these changes will turn it off.")
        : (pinned ? "Saving will pin this server's certificate. Compare its SHA-256 fingerprint on the box itself first."
          : ["core", "scale", "quantastor"].includes(currentSetupPlatform()) ? "Certificate pinning is off." : "");
    }
    if (elements.setupTrustRemoteTlsButton) {
      elements.setupTrustRemoteTlsButton.textContent = pinned ? "Replace saved certificate" : "Pin this certificate";
      elements.setupTrustRemoteTlsButton.classList.toggle("hidden", pinned && !inspected);
    }
    if (elements.setupAddPinnedTlsButton) {
      elements.setupAddPinnedTlsButton.classList.toggle("hidden", !(pinned && inspected));
    }
    if (!elements.setupVerifySslHelp) {
      return;
    }
    const customBundlePath = elements.setupTlsCaBundlePath?.value?.trim();
    const serverName = collectTlsServerName();
    if (elements.setupVerifySsl?.checked) {
      elements.setupVerifySslHelp.textContent = customBundlePath
        ? `Certificate checks are on, using ${customBundlePath}.${serverName ? ` The certificate must be issued for ${serverName}.` : ""}`
        : `Certificate checks are on.${serverName ? ` The certificate must be issued for ${serverName}.` : ""} If your NAS uses a self-signed certificate, use 'Pin this certificate' below.`;
      return;
    }
    elements.setupVerifySslHelp.textContent = "Certificate checks are off. Anyone on the network could impersonate this server.";
  }

  function historyRowCountForSystem(systemId) {
    const rows = state.historyRowCounts?.[systemId];
    return Number.isFinite(rows) ? rows : null;
  }

  function describeHistoryDeletion(systemId) {
    const rows = systemId ? historyRowCountForSystem(systemId) : null;
    return rows === null
      ? "Also delete its history"
      : `Also delete its history (${rows.toLocaleString()} row${rows === 1 ? "" : "s"})`;
  }

  async function loadHistoryRowCounts({ quiet = true } = {}) {
    try {
      const payload = await fetchJson("/api/admin/history/systems");
      const counts = {};
      (Array.isArray(payload.systems) ? payload.systems : []).forEach((item) => {
        if (item && typeof item.system_id === "string") {
          counts[item.system_id] = Number(item.total_rows) || 0;
        }
      });
      state.historyRowCounts = counts;
      return counts;
    } catch (error) {
      if (!quiet) {
        setBanner(`Unable to count saved history: ${error.message || error}`, "error");
      }
      return null;
    }
  }

  function hasUnsavedSetupChanges() {
    return Boolean(state.setupDirty);
  }

  async function confirmDiscardSetupChanges(trigger = null) {
    if (!hasUnsavedSetupChanges()) return true;
    const loadedSystem = getSystemById(state.loadedSystemId);
    const target = loadedSystem ? loadedSystem.label || loadedSystem.id : "the new system";
    return confirmActionDialog("Discard unsaved changes?", `Discard unsaved changes to ${target}?`, "Discard changes", trigger);
  }

  function renderExistingSystems() {
    if (!elements.currentSystemsList || !elements.currentDefaultSystem) {
      return;
    }
    ensureExistingSystemSelection();
    elements.currentDefaultSystem.textContent = state.defaultSystemId ? `Default: ${state.defaultSystemId}` : "No default";

    if (elements.existingSystemSelect) {
      elements.existingSystemSelect.innerHTML = state.systems.length
        ? state.systems
            .map((system) => `<option value="${escapeHtml(system.id)}">${escapeHtml(system.label || system.id)}</option>`)
            .join("")
        : '<option value="">No systems saved yet</option>';
      elements.existingSystemSelect.value = state.selectedExistingSystemId || "";
      elements.existingSystemSelect.disabled = !state.systems.length;
    }

    const selectedSystem = getSystemById(state.selectedExistingSystemId);
    const deleteBlocked = String(selectedSystem?.delete_blocked_reason || "").trim();
    if (elements.existingSystemDeleteButton) {
      elements.existingSystemDeleteButton.disabled = !selectedSystem || Boolean(deleteBlocked);
    }
    if (elements.existingSystemDeleteHistoryToggle) {
      elements.existingSystemDeleteHistoryToggle.disabled = !selectedSystem || Boolean(deleteBlocked);
      if (!selectedSystem || deleteBlocked) {
        elements.existingSystemDeleteHistoryToggle.checked = false;
      }
    }
    if (elements.existingSystemDeleteHistoryLabel) {
      elements.existingSystemDeleteHistoryLabel.textContent = describeHistoryDeletion(selectedSystem?.id);
    }
    if (elements.existingSystemResetButton) {
      elements.existingSystemResetButton.disabled = !state.loadedSystemId;
    }
    if (elements.existingSystemHelp) {
      if (!selectedSystem) {
        elements.existingSystemHelp.textContent = "No systems yet. Fill in the form to add the first one.";
      } else if (deleteBlocked) {
        elements.existingSystemHelp.textContent = `${isEditingLoadedSystem() ? `Editing ${selectedSystem.label || selectedSystem.id}. ` : ""}${deleteBlocked}`;
      } else if (isEditingLoadedSystem()) {
        elements.existingSystemHelp.textContent = `Editing ${selectedSystem.label || selectedSystem.id}.`;
      } else {
        elements.existingSystemHelp.textContent = `Select to edit ${selectedSystem.label || selectedSystem.id}.`;
      }
    }
    if (elements.existingSystemSummary) {
      const summaryChips = selectedSystem
        ? [
            selectedSystem.platform ? `Platform: ${selectedSystem.platform}` : null,
            selectedSystem.truenas_host ? `Host: ${selectedSystem.truenas_host}` : null,
            selectedSystem.default_profile_id ? `Profile: ${selectedSystem.default_profile_id}` : "Profile: auto",
            `${Array.isArray(selectedSystem.storage_views) ? selectedSystem.storage_views.length : 0} storage views`,
            selectedSystem.ha_enabled ? `${Array.isArray(selectedSystem.ha_nodes) ? selectedSystem.ha_nodes.length : 0} HA nodes` : null,
            selectedSystem.verify_ssl ? "TLS verify on" : "TLS verify off",
            selectedSystem.tls_server_name ? `Verify as: ${selectedSystem.tls_server_name}` : null,
            selectedSystem.tls_pin_leaf ? "Server certificate pinned"
              : selectedSystem.tls_ca_bundle_path ? "Custom TLS trust bundle" : "System/public trust only",
            selectedSystem.ssh_enabled ? "SSH enabled" : "SSH optional",
          ].filter(Boolean)
        : [];
      elements.existingSystemSummary.innerHTML = summaryChips
        .map((item) => `<span class="meta-chip">${escapeHtml(item)}</span>`)
        .join("");
    }
    renderExistingSystemCatalog();
  }

  function renderExistingSystemCatalog() {
    if (!elements.currentSystemsList || !elements.currentDefaultSystem) return;
    elements.currentDefaultSystem.textContent = state.defaultSystemId ? `Default: ${state.defaultSystemId}` : "No default";
    elements.currentSystemsList.innerHTML = state.systems.length
      ? state.systems
          .map((system) => {
            const extra = [
              system.platform,
              `${Array.isArray(system.storage_views) ? system.storage_views.length : 0} views`,
              system.ha_enabled ? `${Array.isArray(system.ha_nodes) ? system.ha_nodes.length : 0} HA nodes` : null,
              system.ssh_enabled ? "SSH enabled" : "SSH optional",
            ].filter(Boolean).join(" / ");
            const classes = ["pill"];
            if (system.id === state.defaultSystemId) {
              classes.push("is-default");
            }
            if (system.id === state.selectedExistingSystemId) {
              classes.push("is-selected");
            }
            return `<button class="${classes.join(" ")}" type="button" data-existing-system-id="${escapeHtml(system.id)}"><strong>${escapeHtml(system.label || system.id)}</strong> ${escapeHtml(extra)}</button>`;
          })
          .join("")
      : '<div class="pill">No systems configured yet.</div>';
  }

  function renderProfileOptions() {
    if (!elements.setupProfile) {
      return;
    }
    const selectedValue = elements.setupProfile.value || state.selectedProfileId || "";
    // Chassis and shelf faces only; an M.2 card or a rear 2-bay group is added
    // in step 4 as a storage view (#952).
    const listedProfiles = state.profiles.filter((profile) => profile.system_layout !== false);
    // A system saved with a card or rear-group layout keeps it until the
    // operator picks another, so Save does not change it.
    const currentProfile = listedProfiles.some((profile) => profile.id === selectedValue)
      ? null
      : getProfileById(selectedValue);
    const options = ['<option value="">Detect automatically</option>'].concat(
      listedProfiles.map((profile) => `<option value="${escapeHtml(profile.id)}">${escapeHtml(profile.label)}</option>`),
      currentProfile
        ? [`<option value="${escapeHtml(currentProfile.id)}">${escapeHtml(`Current: ${currentProfile.label}`)}</option>`]
        : []
    );
    elements.setupProfile.innerHTML = options.join("");
    if (selectedValue && state.profiles.some((profile) => profile.id === selectedValue)) {
      elements.setupProfile.value = selectedValue;
      state.selectedProfileId = selectedValue;
    } else {
      elements.setupProfile.value = "";
      state.selectedProfileId = "";
    }
    elements.bmcBays?.sync();
  }

  function currentPinnedProfileId() {
    return elements.setupProfile?.value || state.selectedProfileId || "";
  }

  function currentPinnedProfile() {
    const explicitId = currentPinnedProfileId();
    if (!explicitId) {
      return null;
    }
    return state.profiles.find((profile) => profile.id === explicitId) || null;
  }

  function getProfileById(profileId) {
    if (!profileId) {
      return null;
    }
    return state.profiles.find((profile) => profile.id === profileId) || null;
  }

  function orderedStorageViewProfiles() {
    const pinnedId = currentPinnedProfileId();
    const orderedIds = [];
    if (pinnedId) {
      orderedIds.push(pinnedId);
    }
    state.profiles
      .filter((profile) => String(profile.id || "").startsWith("generic-"))
      .forEach((profile) => {
        if (!orderedIds.includes(profile.id)) {
          orderedIds.push(profile.id);
        }
      });
    state.profiles.forEach((profile) => {
      if (!orderedIds.includes(profile.id)) {
        orderedIds.push(profile.id);
      }
    });
    return orderedIds
      .map((profileId) => getProfileById(profileId))
      .filter(Boolean);
  }

  function currentLiveEnclosures() {
    const systemId = currentStorageViewSystemId();
    if (!systemId || state.liveEnclosuresSystemId !== systemId) {
      return [];
    }
    return Array.isArray(state.liveEnclosures) ? state.liveEnclosures : [];
  }

  function currentAutomaticViewOrder() {
    const systemId = currentStorageViewSystemId();
    if (!systemId || state.automaticViewOrderSystemId !== systemId) {
      return null;
    }
    return Array.isArray(state.automaticViewOrder) ? state.automaticViewOrder : null;
  }

  function liveEnclosureMatchesForProfile(profileId) {
    const normalizedProfileId = String(profileId || "");
    if (!normalizedProfileId) {
      return [];
    }
    return currentLiveEnclosures().filter(
      (enclosure) => String(enclosure?.profile_id || "") === normalizedProfileId
    );
  }

  function storageViewTemplateProfileIds() {
    // Profiles whose hardware a virtual or internal template already offers,
    // so Add a view lists that hardware once (#952).
    return new Set(
      state.storageViewTemplates
        .filter((template) => template.kind !== "ses_enclosure" && template.same_hardware_profile_id)
        .map((template) => template.same_hardware_profile_id)
    );
  }

  function addableStorageViewProfiles() {
    const templateProfileIds = storageViewTemplateProfileIds();
    return orderedStorageViewProfiles().filter(
      (profile) => liveEnclosureMatchesForProfile(profile?.id).length === 0 && !templateProfileIds.has(profile?.id)
    );
  }

  function hiddenLiveChassisProfiles() {
    const templateProfileIds = storageViewTemplateProfileIds();
    return orderedStorageViewProfiles().filter(
      (profile) => liveEnclosureMatchesForProfile(profile?.id).length > 0 && !templateProfileIds.has(profile?.id)
    );
  }

  function previewProfile() {
    const pinnedProfile = currentPinnedProfile();
    if (pinnedProfile) {
      return pinnedProfile;
    }
    return state.profiles[0] || null;
  }

  const BUILDER_ORDERING_LABELS = {
    "source-layout": "Same as the source layout",
    "row-major-bottom": "Bottom-up by rows",
    "row-major-top": "Top-down by rows",
    "column-major-bottom": "Bottom-up by columns",
    "column-major-top": "Top-down by columns",
    "custom-layout": "Typed bay numbers",
  };

  function builderOrderingLabel(ordering) {
    return BUILDER_ORDERING_LABELS[ordering] || BUILDER_ORDERING_LABELS["row-major-bottom"];
  }

  function applyProfilePreviewGeometry(grid, geometry) {
    if (!grid) {
      return;
    }
    grid.classList.add("is-row-renderer");
    grid.dataset.faceStyle = geometry.faceStyle;
    grid.dataset.latchEdge = geometry.latchEdge;
    grid.dataset.driveScale = geometry.driveScale;
    grid.dataset.layoutMode = geometry.layoutMode;
    grid.dataset.layoutRows = String(geometry.rows.length || 0);
  }

  function clearProfilePreviewGeometry(grid) {
    if (!grid) {
      return;
    }
    grid.classList.remove("is-row-renderer");
    delete grid.dataset.faceStyle;
    delete grid.dataset.latchEdge;
    delete grid.dataset.driveScale;
    delete grid.dataset.layoutMode;
    delete grid.dataset.layoutRows;
  }

  function firstBayOf(profile) {
    return firstBayNumber(profile, state.siteFirstBay);
  }

  function setNote(element, text) {
    if (element) {
      element.textContent = text;
      element.classList.toggle("hidden", !text);
    }
  }

  function defaultProfilePreviewCell(slotValue, firstBay = 0) {
    if (slotValue === null || slotValue === undefined) {
      return '<div class="profile-preview-cell is-gap">Gap</div>';
    }
    return `<div class="profile-preview-cell">${escapeHtml(String(slotValue + firstBay).padStart(2, "0"))}</div>`;
  }

  function renderProfilePreviewCells(previewRows, columnCount, { profile = null, cellRenderer = defaultProfilePreviewCell } = {}) {
    const geometry = buildProfilePreviewGeometry(profile, previewRows, columnCount);
    return geometry.rows
      .map((row) => {
        const paddedRow = row.slice();
        while (paddedRow.length < geometry.columnCount) {
          paddedRow.push(null);
        }
        const rowGroups = splitProfilePreviewRowIntoGroups(paddedRow, geometry);
        const isFlatTopLoaderGrouping = String(geometry.layoutMode || "").startsWith("top-loader") && rowGroups.length > 1;
        const breakpoints = profilePreviewBreakpoints(rowGroups);
        const rowMarkup = paddedRow
          .map((slotValue, index) => {
            const divider = isFlatTopLoaderGrouping && breakpoints.includes(index + 1)
              ? '<span class="profile-preview-divider" aria-hidden="true"></span>'
              : "";
            return `${cellRenderer(slotValue, firstBayOf(profile))}${divider}`;
          })
          .join("");
        const template = isFlatTopLoaderGrouping
          ? profilePreviewFlatGroupedTemplate(paddedRow.length, breakpoints)
          : `repeat(${geometry.columnCount}, minmax(0, 1fr))`;
        return `<div class="profile-preview-row${isFlatTopLoaderGrouping ? " is-flat-grouped" : ""}" style="grid-template-columns: ${template}">${rowMarkup}</div>`;
      })
      .join("");
  }

  function parseRowGroupsText(value) {
    return String(value || "")
      .split(/[,\s]+/)
      .map((item) => Number.parseInt(item, 10))
      .filter((item) => !Number.isNaN(item) && item > 0);
  }

  function profileRowGroupsText(profile) {
    return Array.isArray(profile?.row_groups) ? profile.row_groups.filter(Boolean).join(",") : "";
  }

  function currentBuilderOrdering(sourceProfile, rows, columns, slotCount, { allowFallback = false } = {}) {
    const rawOrdering = elements.profileBuilderOrdering?.value || "";
    if (rawOrdering) {
      return rawOrdering;
    }
    if (!allowFallback) {
      return "source-layout";
    }
    const sourceLayout = sourceProfile ? buildProfileRows(sourceProfile) : [];
    const detected = detectGeneratedLayoutOrdering(sourceLayout, rows, columns, slotCount);
    return detected || "source-layout";
  }

  function resolveBuilderDraftLayout(draft, sourceProfile) {
    const ordering = String(draft?.ordering_preset || "source-layout");
    const usesSourceLayout = ordering === "source-layout" && builderDraftUsesSourceLayout(draft, sourceProfile);

    // Bays sit at whole row and column positions; a fractional size cannot be laid out (#1032).
    if (![draft?.rows, draft?.columns, draft?.slot_count].every((value) => Number.isInteger(Number(value)))) {
      const error = "Rows, columns and visible bays must be whole numbers.";
      return {
        previewRows: [],
        slotLayoutForSave: null,
        badge: "Draft",
        summary: error,
        error,
        fixHint: "use whole numbers before save",
        orderingLabel: builderOrderingLabel(ordering),
      };
    }

    if (ordering === "custom-layout") {
      const parsed = parseProfileLayoutText(draft.layout_text, draft.rows, draft.columns, draft.slot_count, draft.slot_number_base);
      if (parsed.error) {
        return {
          previewRows: [],
          slotLayoutForSave: null,
          badge: "Custom Matrix",
          summary: parsed.error,
          error: parsed.error,
          fixHint: "fix custom matrix before save",
          orderingLabel: builderOrderingLabel(ordering),
        };
      }
      return {
        previewRows: parsed.layout,
        slotLayoutForSave: parsed.layout,
        badge: "Custom Matrix",
        summary: `Using the custom slot matrix for a ${draft.rows} x ${draft.columns} layout with ${draft.slot_count} visible bays.`,
        error: null,
        orderingLabel: builderOrderingLabel(ordering),
      };
    }

    if (usesSourceLayout) {
      const shownProfile = keptBuilderLayout(draft, sourceProfile) || sourceProfile;
      return {
        previewRows: buildProfileRows(shownProfile),
        slotLayoutForSave: null,
        badge: "Source Layout",
        summary: `Same layout as ${shownProfile.label}. Change rows, columns or visible bays to renumber it.`,
        error: null,
        orderingLabel: builderOrderingLabel(ordering),
      };
    }

    const effectiveOrdering = ordering === "source-layout" ? "row-major-bottom" : ordering;
    const generatedRows = buildRectangularProfileLayout(draft.rows, draft.columns, draft.slot_count, effectiveOrdering);
    const orderingLabel = builderOrderingLabel(effectiveOrdering);
    const summary = ordering === "source-layout"
      ? `Rows or columns no longer match ${sourceProfile?.label || "the source layout"}, so bays are numbered bottom-up by rows. Pick another order or type the bay numbers yourself.`
      : `Generating a ${orderingLabel.toLowerCase()} ${draft.rows} x ${draft.columns} profile with ${draft.slot_count} visible bays.`;
    return {
      previewRows: generatedRows,
      slotLayoutForSave: generatedRows,
      badge: ordering === "source-layout" ? "Draft" : orderingLabel,
      summary,
      error: null,
      orderingLabel,
    };
  }

  function suggestedCustomProfileId(profile) {
    const base = profile?.is_custom
      ? slugify(profile.id || profile.label || "custom-profile", "custom-profile")
      : slugify(`custom-${profile?.id || profile?.label || "profile"}`, "custom-profile");
    let candidate = base;
    let suffix = 2;
    const reserved = new Set(state.profiles.map((item) => item.id).filter(Boolean));
    if (profile?.is_custom) {
      reserved.delete(profile.id);
    }
    while (reserved.has(candidate)) {
      candidate = `${base}-${suffix}`;
      suffix += 1;
    }
    return candidate;
  }

  // A loaded draft keeps its own source; clicking another card only selects it (#2002).
  function currentBuilderSourceProfile() {
    return state.profileBuilderSourceId ? getProfileById(state.profileBuilderSourceId) : previewProfile();
  }

  function missingBuilderSourceText() {
    return state.profileBuilderSourceId
      ? "The layout this draft was loaded from is gone. Pick another one and press Load selected."
      : "Pick a layout to preview it.";
  }

  function builderFirstBay() {
    return state.profileBuilderFirstBay ?? firstBayOf(currentBuilderSourceProfile());
  }

  // Saving without a first bay number keeps the one of the layout that has this
  // ID, or else the source's (ProfileBuilderService.save_profile).
  function inheritedFirstBay(draft, sourceProfile) {
    return firstBayOf(existingBuilderLayout(draft) || sourceProfile);
  }

  function existingBuilderLayout(draft) {
    const id = draft.id.replace(/[^a-z0-9_-]+/gi, "-").replace(/^[-_]+|[-_]+$/g, "").toLowerCase();
    const existing = getProfileById(id);
    return existing?.is_custom ? existing : null;
  }

  // "Same as the source layout" saved over a layout of the same size keeps that
  // layout's bays, not the source's (ProfileBuilderService.save_profile).
  function keptBuilderLayout(draft, sourceProfile) {
    const existing = existingBuilderLayout(draft);
    return draft.ordering_preset === "source-layout"
      && builderDraftUsesSourceLayout(draft, sourceProfile)
      && builderDraftUsesSourceLayout(draft, existing) ? existing : null;
  }

  function readProfileBuilderDraft({ allowFallback = false } = {}) {
    const sourceProfile = currentBuilderSourceProfile();
    const rawLabel = elements.profileBuilderLabel?.value?.trim() || "";
    const rawRows = Number(elements.profileBuilderRows?.value) || 0;
    const rawColumns = Number(elements.profileBuilderColumns?.value) || 0;
    const rawSlotCount = Number(elements.profileBuilderSlotCount?.value) || 0;
    const resolvedRows = Math.max(1, rawRows || Number(sourceProfile?.rows) || 1);
    const resolvedColumns = Math.max(1, rawColumns || Number(sourceProfile?.columns) || 1);
    const resolvedSlotCount = Math.max(
      1,
      rawSlotCount || Number(sourceProfile?.slot_count) || (Number(sourceProfile?.rows) || 1) * (Number(sourceProfile?.columns) || 1)
    );
    if (
      !allowFallback
      && !rawLabel
      && !rawRows
      && !rawColumns
      && !rawSlotCount
      && !elements.profileBuilderId?.value?.trim()
    ) {
      return null;
    }

    const fallbackLayoutText = allowFallback && sourceProfile
      ? serializeProfileLayoutText(buildProfileRows(sourceProfile), builderFirstBay())
      : "";

    const draft = {
      source_profile_id: sourceProfile?.id || null,
      id: elements.profileBuilderId?.value?.trim() || (allowFallback ? suggestedCustomProfileId(sourceProfile) : ""),
      label: rawLabel || (allowFallback ? (sourceProfile?.label || "Custom Profile") : ""),
      eyebrow: elements.profileBuilderEyebrow?.value?.trim() || (allowFallback ? (sourceProfile?.eyebrow || "") : ""),
      summary: elements.profileBuilderSummary?.value?.trim() || (allowFallback ? (sourceProfile?.summary || "") : ""),
      panel_title: elements.profileBuilderPanelTitle?.value?.trim() || (allowFallback ? (sourceProfile?.panel_title || "") : ""),
      edge_label: elements.profileBuilderEdgeLabel?.value?.trim() || (allowFallback ? (sourceProfile?.edge_label || "") : ""),
      face_style: elements.profileBuilderFaceStyle?.value || (allowFallback ? (sourceProfile?.face_style || "front-drive") : "front-drive"),
      latch_edge: elements.profileBuilderLatchEdge?.value || (allowFallback ? (sourceProfile?.latch_edge || "bottom") : "bottom"),
      bay_size: elements.profileBuilderBaySize?.value || (allowFallback ? (sourceProfile?.bay_size || null) : null),
      rows: resolvedRows,
      columns: resolvedColumns,
      slot_count: resolvedSlotCount,
      ordering_preset: currentBuilderOrdering(sourceProfile, resolvedRows, resolvedColumns, resolvedSlotCount, { allowFallback }),
      slot_number_base: builderFirstBay(),
      layout_text: elements.profileBuilderLayoutText?.value || fallbackLayoutText,
      row_groups: parseRowGroupsText(elements.profileBuilderRowGroups?.value || (allowFallback ? profileRowGroupsText(sourceProfile) : "")),
    };
    const keptLayout = keptBuilderLayout(draft, sourceProfile);
    if (keptLayout && !state.profileBuilderFirstBayTyped) {
      draft.slot_number_base = firstBayOf(keptLayout);
    }
    return draft;
  }

  function builderDraftUsesSourceLayout(draft, sourceProfile) {
    if (!draft || !sourceProfile) {
      return false;
    }
    const sourceSlotCount = Number(sourceProfile.slot_count) || countSlots(buildProfileRows(sourceProfile));
    return Number(draft.rows) === Number(sourceProfile.rows)
      && Number(draft.columns) === Number(sourceProfile.columns)
      && Number(draft.slot_count) === Number(sourceSlotCount);
  }

  function resetProfileBuilder({ keepResult = false } = {}) {
    state.profileBuilderGeneration = (state.profileBuilderGeneration || 0) + 1;
    retireAdminEditorControls({ builderOnly: true });
    state.loadedBuilderProfileId = "";
    state.profileBuilderSourceId = "";
    state.profileBuilderFirstBay = null;
    state.profileBuilderFirstBayTyped = false;
    if (elements.profileBuilderId) {
      elements.profileBuilderId.value = "";
    }
    if (elements.profileBuilderLabel) {
      elements.profileBuilderLabel.value = "";
    }
    if (elements.profileBuilderEyebrow) {
      elements.profileBuilderEyebrow.value = "";
    }
    if (elements.profileBuilderSummary) {
      elements.profileBuilderSummary.value = "";
    }
    if (elements.profileBuilderPanelTitle) {
      elements.profileBuilderPanelTitle.value = "";
    }
    if (elements.profileBuilderEdgeLabel) {
      elements.profileBuilderEdgeLabel.value = "";
    }
    if (elements.profileBuilderFaceStyle) {
      elements.profileBuilderFaceStyle.value = "front-drive";
    }
    if (elements.profileBuilderLatchEdge) {
      elements.profileBuilderLatchEdge.value = "bottom";
    }
    if (elements.profileBuilderBaySize) {
      elements.profileBuilderBaySize.value = "";
    }
    if (elements.profileBuilderRows) {
      elements.profileBuilderRows.value = "1";
    }
    if (elements.profileBuilderColumns) {
      elements.profileBuilderColumns.value = "1";
    }
    if (elements.profileBuilderSlotCount) {
      elements.profileBuilderSlotCount.value = "1";
    }
    if (elements.profileBuilderOrdering) {
      elements.profileBuilderOrdering.value = "source-layout";
    }
    if (elements.profileBuilderRowGroups) {
      elements.profileBuilderRowGroups.value = "";
    }
    if (elements.profileBuilderLayoutText) {
      elements.profileBuilderLayoutText.value = "";
    }
    if (elements.profileBuilderResult && !keepResult) {
      elements.profileBuilderResult.textContent = "Pick a layout on the left, change it, then save.";
    }
    renderProfileBuilder();
  }

  function loadProfileIntoBuilder(profile = previewProfile()) {
    if (!profile) {
      setBanner("Choose a profile first so the builder has a source to clone.", "error");
      return;
    }
    state.loadedBuilderProfileId = profile.is_custom ? profile.id : "";
    state.profileBuilderSourceId = profile.id;
    state.profileBuilderFirstBay = firstBayOf(profile);
    state.profileBuilderFirstBayTyped = false;
    state.profileBuilderGeneration = (state.profileBuilderGeneration || 0) + 1;
    retireAdminEditorControls({ builderOnly: true });
    if (elements.profileBuilderId) {
      elements.profileBuilderId.value = profile.is_custom ? profile.id : suggestedCustomProfileId(profile);
    }
    if (elements.profileBuilderLabel) {
      elements.profileBuilderLabel.value = profile.label || "";
    }
    if (elements.profileBuilderEyebrow) {
      elements.profileBuilderEyebrow.value = profile.eyebrow || "";
    }
    if (elements.profileBuilderSummary) {
      elements.profileBuilderSummary.value = profile.summary || "";
    }
    if (elements.profileBuilderPanelTitle) {
      elements.profileBuilderPanelTitle.value = profile.panel_title || "";
    }
    if (elements.profileBuilderEdgeLabel) {
      elements.profileBuilderEdgeLabel.value = profile.edge_label || "";
    }
    if (elements.profileBuilderFaceStyle) {
      elements.profileBuilderFaceStyle.value = profile.face_style || "front-drive";
    }
    if (elements.profileBuilderLatchEdge) {
      elements.profileBuilderLatchEdge.value = profile.latch_edge || "bottom";
    }
    if (elements.profileBuilderBaySize) {
      elements.profileBuilderBaySize.value = profile.bay_size || "";
    }
    if (elements.profileBuilderRows) {
      elements.profileBuilderRows.value = String(Number(profile.rows) || 1);
    }
    if (elements.profileBuilderColumns) {
      elements.profileBuilderColumns.value = String(Number(profile.columns) || 1);
    }
    if (elements.profileBuilderSlotCount) {
      const slotCount = Number(profile.slot_count) || countSlots(buildProfileRows(profile));
      elements.profileBuilderSlotCount.value = String(slotCount || 1);
    }
    const profileRows = buildProfileRows(profile);
    const profileSlotCount = Number(profile.slot_count) || countSlots(profileRows);
    const detectedOrdering = detectGeneratedLayoutOrdering(profileRows, Number(profile.rows) || 1, Number(profile.columns) || 1, profileSlotCount);
    if (elements.profileBuilderOrdering) {
      elements.profileBuilderOrdering.value = detectedOrdering || "source-layout";
    }
    if (elements.profileBuilderRowGroups) {
      elements.profileBuilderRowGroups.value = profileRowGroupsText(profile);
    }
    if (elements.profileBuilderLayoutText) {
      elements.profileBuilderLayoutText.value = serializeProfileLayoutText(profileRows, firstBayOf(profile));
    }
    if (elements.profileBuilderResult) {
      elements.profileBuilderResult.textContent = profile.is_custom
        ? `Loaded ${profile.label || profile.id}. Save with the same ID to update it, or change the ID to save a copy.`
        : `Loaded the built-in layout ${profile.label || profile.id}. Give it a new ID and save.`;
    }
    renderProfileBuilder();
  }

  function renderProfileBuilder() {
    if (
      !elements.profileBuilderPreviewSummary
      || !elements.profileBuilderPreviewGrid
      || !elements.profileBuilderPreviewMeta
      || !elements.profileBuilderPreviewBadge
      || !elements.profileBuilderDeleteButton
      || !elements.profileBuilderBadge
      || !elements.profileBuilderOrdering
      || !elements.profileBuilderLayoutEditor
    ) {
      return;
    }

    const sourceProfile = currentBuilderSourceProfile();
    const draft = readProfileBuilderDraft({ allowFallback: true });
    if (!draft || !sourceProfile) {
      elements.profileBuilderBadge.textContent = "Layout";
      elements.profileBuilderPreviewBadge.textContent = "Draft";
      elements.profileBuilderPreviewSummary.textContent = missingBuilderSourceText();
      elements.profileBuilderPreviewGrid.innerHTML = "";
      elements.profileBuilderPreviewMeta.innerHTML = "";
      clearProfilePreviewGeometry(elements.profileBuilderPreviewGrid);
      elements.profileBuilderDeleteButton.disabled = true;
      elements.profileBuilderOrdering.dataset.previousValue = "source-layout";
      elements.profileBuilderLayoutEditor.classList.add("hidden");
      return;
    }

    const layoutResolution = resolveBuilderDraftLayout(draft, sourceProfile);
    const previewRows = Array.isArray(layoutResolution.previewRows) ? layoutResolution.previewRows : [];
    const columnCount = previewRows.length
      ? Math.max(1, ...previewRows.map((row) => (Array.isArray(row) ? row.length : 0)))
      : Math.max(1, Number(draft.columns) || 1);
    elements.profileBuilderBadge.textContent = state.loadedBuilderProfileId ? "Editing" : "New copy";
    elements.profileBuilderPreviewBadge.textContent = layoutResolution.badge;
    elements.profileBuilderPreviewSummary.textContent = layoutResolution.summary;
    elements.profileBuilderPreviewGrid.style.gridTemplateColumns = "";
    applyProfilePreviewGeometry(
      elements.profileBuilderPreviewGrid,
      buildProfilePreviewGeometry(draft, previewRows, columnCount)
    );
    elements.profileBuilderPreviewGrid.innerHTML = renderProfilePreviewCells(previewRows, columnCount, { profile: draft });
    elements.profileBuilderOrdering.dataset.previousValue = draft.ordering_preset;
    elements.profileBuilderLayoutEditor.classList.toggle("hidden", draft.ordering_preset !== "custom-layout");
    if (elements.profileBuilderFirstBay) {
      elements.profileBuilderFirstBay.value = state.profileBuilderFirstBay ?? "";
      elements.profileBuilderFirstBay.placeholder = String(draft.slot_number_base);
      setNote(elements.profileBuilderLayoutNote, draft.ordering_preset === "custom-layout"
        ? describeHighestBay(previewRows, draft.slot_number_base)
        : "");
    }
    const chips = [
      `${draft.rows} rows`,
      `${draft.columns} columns`,
      `${draft.slot_count} visible bays`,
      layoutResolution.orderingLabel ? `order: ${layoutResolution.orderingLabel}` : null,
      draft.bay_size ? `${draft.bay_size}" media` : null,
      draft.face_style || null,
      draft.latch_edge ? `latch: ${draft.latch_edge}` : null,
      draft.row_groups.length ? `groups: ${draft.row_groups.join("-")}` : null,
      layoutResolution.error ? layoutResolution.fixHint || "fix custom matrix before save" : null,
      sourceProfile?.source ? `source: ${sourceProfile.source}` : null,
      Number(sourceProfile?.reference_count || 0) > 0 ? `${sourceProfile.reference_count} refs` : null,
    ].filter(Boolean);
    elements.profileBuilderPreviewMeta.innerHTML = chips
      .map((item) => `<span class="meta-chip">${escapeHtml(item)}</span>`)
      .join("");
    const loadedProfile = state.loadedBuilderProfileId
      ? getProfileById(state.loadedBuilderProfileId)
      : null;
    const referenceCount = profileReferenceCount(loadedProfile);
    elements.profileBuilderDeleteButton.disabled = !(loadedProfile && loadedProfile.is_custom) || referenceCount > 0;
    elements.profileBuilderDeleteButton.title = referenceCount > 0 ? describeProfileReferences(referenceCount) : "";
    lockActionsIfStopped();
  }

  function profileReferenceCount(profile) {
    return Math.max(0, Number(profile?.reference_count) || 0);
  }

  function describeProfileReferences(count) {
    return `Used by ${count} ${count === 1 ? "system" : "systems"}`;
  }

  function renderProfilePreview() {
    const profile = previewProfile();
    if (!elements.profilePreviewSummary || !elements.profilePreviewGrid || !elements.profilePreviewMeta || !elements.profilePreviewBadge) {
      return;
    }
    if (!profile) {
      elements.profilePreviewBadge.textContent = "No profiles";
      elements.profilePreviewSummary.textContent = "No enclosure profiles are loaded right now.";
      elements.profilePreviewGrid.innerHTML = "";
      elements.profilePreviewMeta.innerHTML = "";
      clearProfilePreviewGeometry(elements.profilePreviewGrid);
      return;
    }

    const previewRows = buildProfileRows(profile);
    const columnCount = Math.max(
      1,
      ...previewRows.map((row) => (Array.isArray(row) ? row.length : 0))
    );
    elements.profilePreviewBadge.textContent = elements.setupProfile?.value ? "Pinned Profile" : "Auto Preview";
    elements.profilePreviewSummary.textContent = profile.summary
      || "Profile preview for the currently selected enclosure layout.";
    elements.profilePreviewGrid.style.gridTemplateColumns = "";
    applyProfilePreviewGeometry(
      elements.profilePreviewGrid,
      buildProfilePreviewGeometry(profile, previewRows, columnCount)
    );
    elements.profilePreviewGrid.innerHTML = renderProfilePreviewCells(previewRows, columnCount, { profile });
    const slotCount = Number(profile.slot_count) || countSlots(previewRows);
    const chips = [
      `${profile.rows} rows`,
      `${profile.columns} columns`,
      `${slotCount} visible bays`,
      profile.bay_size ? `${profile.bay_size}" media` : null,
      profile.face_style ? profile.face_style : null,
      profile.source ? profile.source : null,
      Number(profile.reference_count || 0) > 0 ? `${profile.reference_count} refs` : null,
    ].filter(Boolean);
    elements.profilePreviewMeta.innerHTML = chips
      .map((item) => `<span class="meta-chip">${escapeHtml(item)}</span>`)
      .join("");
  }

  function renderProfileCatalog() {
    if (!elements.profileCatalog || !elements.profileCatalogCount) {
      return;
    }
    const activeId = previewProfile()?.id || "";
    elements.profileCatalogCount.textContent = `${state.profiles.length} profiles`;
    elements.profileCatalog.innerHTML = state.profiles
      .map((profile) => {
        const classes = ["profile-card"];
        if (profile.id === activeId) {
          classes.push("is-selected");
        }
        const meta = [
          `${profile.rows}x${profile.columns}`,
          `${profile.slot_count || 0} bays`,
          profile.bay_size ? `${profile.bay_size}"` : null,
          profile.source || null,
          Number(profile.reference_count || 0) > 0 ? `${profile.reference_count} refs` : null,
        ].filter(Boolean);
        return `
          <button class="${classes.join(" ")}" data-profile-id="${escapeHtml(profile.id)}" type="button" aria-pressed="${profile.id === activeId}">
            <span class="profile-card-header">
              <span>
                <span class="profile-card-title">${escapeHtml(profile.label)}</span>
                <span class="profile-card-description">${escapeHtml(profile.summary || "Reusable enclosure layout profile.")}</span>
              </span>
              <span class="badge">${escapeHtml(profile.id)}</span>
            </span>
            <span class="profile-meta">
              ${meta.map((item) => `<span>${escapeHtml(item)}</span>`).join("")}
            </span>
          </button>
        `;
      })
      .join("");
  }

  function getStorageViewTemplate(templateId) {
    return state.storageViewTemplates.find((template) => template.id === templateId) || null;
  }

  function storageViewAddValueForProfile(profileId) {
    return `profile:${profileId}`;
  }

  function storageViewAddProfileId(value) {
    const normalized = String(value || "");
    return normalized.startsWith("profile:") ? normalized.slice("profile:".length) : "";
  }

  function storageViewTemplateOptionsHtml() {
    if (!state.storageViewTemplates.length) {
      return '<option value="">No templates loaded</option>';
    }
    return state.storageViewTemplates
      .map((template) => `<option value="${escapeHtml(template.id)}">${escapeHtml(template.label)}</option>`)
      .join("");
  }

  function storageViewAddHelpText() {
    const systemId = currentStorageViewSystemId();
    const hiddenProfiles = hiddenLiveChassisProfiles();
    if (!systemId) {
      return "";
    }
    if (state.liveEnclosuresLoading) {
      return `Checking what ${systemId} already shows...`;
    }
    if (state.liveEnclosuresError) {
      return `Could not check what ${systemId} already shows, so every layout is listed.`;
    }
    if (hiddenProfiles.length) {
      const labels = hiddenProfiles
        .slice(0, 3)
        .map((profile) => profile.label)
        .join(", ");
      const suffix = hiddenProfiles.length > 3 ? ", and more" : "";
      return `${systemId} already shows ${labels}${suffix}, so those layouts are not listed again.`;
    }
    return "";
  }

  function storageViewAddOptionsHtml() {
    const chassisProfiles = addableStorageViewProfiles();
    const virtualTemplates = state.storageViewTemplates.filter((template) => template.kind !== "ses_enclosure");
    const groups = [];
    if (chassisProfiles.length) {
      groups.push(`
        <optgroup label="Saved Chassis Views">
          ${chassisProfiles
            .map((profile) => {
              const pinned = profile.id === currentPinnedProfileId() ? " (Pinned)" : "";
              return `<option value="${escapeHtml(storageViewAddValueForProfile(profile.id))}">${escapeHtml(profile.label + pinned)}</option>`;
            })
            .join("")}
        </optgroup>
      `);
    }
    if (virtualTemplates.length) {
      groups.push(`
        <optgroup label="Virtual And Internal Views">
          ${virtualTemplates
            .map((template) => `<option value="${escapeHtml(template.id)}">${escapeHtml(template.label)}</option>`)
            .join("")}
        </optgroup>
      `);
    }
    return groups.join("") || '<option value="">No layouts loaded</option>';
  }

  function storageViewAddDefaultValue() {
    const pinnedProfile = currentPinnedProfile();
    const addableProfiles = addableStorageViewProfiles();
    if (pinnedProfile && addableProfiles.some((profile) => profile.id === pinnedProfile.id)) {
      return storageViewAddValueForProfile(pinnedProfile.id);
    }
    // A card or rear-group pin is offered as its internal view (#952).
    const pinnedTemplate = pinnedProfile
      ? state.storageViewTemplates.find(
        (template) => template.kind !== "ses_enclosure" && template.same_hardware_profile_id === pinnedProfile.id
      )
      : null;
    if (pinnedTemplate) {
      return pinnedTemplate.id;
    }
    const firstProfile = addableProfiles[0];
    if (firstProfile) {
      return storageViewAddValueForProfile(firstProfile.id);
    }
    return state.storageViewTemplates.find((template) => template.kind !== "ses_enclosure")?.id || state.storageViewTemplates[0]?.id || "";
  }

  function storageViewProfileOptionsHtml() {
    const options = ['<option value="">Follow current live profile</option>'].concat(
      orderedStorageViewProfiles().map((profile) => `<option value="${escapeHtml(profile.id)}">${escapeHtml(profile.label)}</option>`)
    );
    return options.join("");
  }

  function storageViewTargetOptionsHtml() {
    const options = ['<option value="">Follow current live node</option>'];
    haTargetOptions().filter((node) => node.system_id).forEach((node) => {
      const detail = node.host ? ` (${node.host})` : "";
      const value = node.system_id || "";
      options.push(`<option value="${escapeHtml(value)}">${escapeHtml(`${node.label}${detail}`)}</option>`);
    });
    return options.join("");
  }

  function renderStorageViewTemplateOptions() {
    const addOptionsHtml = storageViewAddOptionsHtml();
    const templateOptionsHtml = storageViewTemplateOptionsHtml();
    const profileOptionsHtml = storageViewProfileOptionsHtml();
    const targetOptionsHtml = storageViewTargetOptionsHtml();
    if (elements.setupStorageViewTemplate) {
      const selectedValue = elements.setupStorageViewTemplate.value || storageViewAddDefaultValue();
      elements.setupStorageViewTemplate.innerHTML = addOptionsHtml;
      const availableValues = new Set(
        [...elements.setupStorageViewTemplate.options].map((option) => option.value)
      );
      elements.setupStorageViewTemplate.value = availableValues.has(selectedValue) ? selectedValue : storageViewAddDefaultValue();
      elements.setupStorageViewTemplate.disabled = elements.setupStorageViewTemplate.options.length === 0;
    }
    if (elements.setupStorageViewTemplateSelect) {
      const selectedValue = elements.setupStorageViewTemplateSelect.value || getSelectedStorageView()?.template_id || state.storageViewTemplates[0]?.id || "";
      elements.setupStorageViewTemplateSelect.innerHTML = templateOptionsHtml;
      elements.setupStorageViewTemplateSelect.value = getStorageViewTemplate(selectedValue)?.id || state.storageViewTemplates[0]?.id || "";
      elements.setupStorageViewTemplateSelect.disabled = !state.storageViewTemplates.length;
    }
    if (elements.setupStorageViewProfile) {
      const selectedValue = elements.setupStorageViewProfile.value || getSelectedStorageView()?.profile_id || "";
      elements.setupStorageViewProfile.innerHTML = profileOptionsHtml;
      const availableValues = new Set(
        [...elements.setupStorageViewProfile.options].map((option) => option.value)
      );
      elements.setupStorageViewProfile.value = availableValues.has(selectedValue) ? selectedValue : "";
      elements.setupStorageViewProfile.disabled = !state.profiles.length;
    }
    if (elements.setupStorageViewTargetSystem) {
      const selectedValue = elements.setupStorageViewTargetSystem.value || getSelectedStorageView()?.binding?.target_system_id || "";
      elements.setupStorageViewTargetSystem.innerHTML = targetOptionsHtml;
      const availableValues = new Set(
        [...elements.setupStorageViewTargetSystem.options].map((option) => option.value)
      );
      elements.setupStorageViewTargetSystem.value = availableValues.has(selectedValue) ? selectedValue : "";
    }
    if (elements.setupStorageViewAddButton) {
      elements.setupStorageViewAddButton.disabled = !elements.setupStorageViewTemplate?.options.length;
    }
  }

  function nextStorageViewOrder() {
    const highest = state.storageViews.reduce((current, storageView) => {
      const order = Number(storageView?.order) || 0;
      return Math.max(current, order);
    }, 0);
    return highest > 0 ? highest + 10 : 10;
  }

  function uniqueStorageViewId(baseId, excludeId = "") {
    const normalizedBase = slugify(baseId, "storage-view");
    let candidate = normalizedBase;
    let suffix = 2;
    const existingIds = new Set(
      state.storageViews
        .map((storageView) => storageView?.id)
        .filter((storageViewId) => storageViewId && storageViewId !== excludeId)
    );
    while (existingIds.has(candidate)) {
      candidate = `${normalizedBase}-${suffix}`;
      suffix += 1;
    }
    return candidate;
  }

  function cloneStorageView(storageView) {
    return JSON.parse(JSON.stringify(storageView || {}));
  }

  function normalizeStorageView(rawView, index = 0, seenIds = null) {
    const template = getStorageViewTemplate(rawView?.template_id) || getStorageViewTemplate("manual-4") || state.storageViewTemplates[0] || null;
    const baseId = rawView?.id || rawView?.label || template?.default_id || `storage-view-${index + 1}`;
    let storageViewId = slugify(baseId, `storage-view-${index + 1}`);
    if (seenIds instanceof Set) {
      let uniqueId = storageViewId;
      let suffix = 2;
      while (seenIds.has(uniqueId)) {
        uniqueId = `${storageViewId}-${suffix}`;
        suffix += 1;
      }
      storageViewId = uniqueId;
      seenIds.add(storageViewId);
    }

    const defaultRender = template?.default_render || {};
    const defaultBinding = template?.default_binding || {};
    const render = {
      show_in_main_ui: rawView?.render?.show_in_main_ui ?? defaultRender.show_in_main_ui ?? true,
      show_in_admin_ui: rawView?.render?.show_in_admin_ui ?? defaultRender.show_in_admin_ui ?? true,
      default_collapsed: rawView?.render?.default_collapsed ?? defaultRender.default_collapsed ?? false,
    };
    const binding = {
      mode: rawView?.binding?.mode || defaultBinding.mode || "auto",
      target_system_id: String(rawView?.binding?.target_system_id || defaultBinding.target_system_id || "").trim(),
      enclosure_ids: Array.isArray(rawView?.binding?.enclosure_ids) ? rawView.binding.enclosure_ids.filter(Boolean) : Array.isArray(defaultBinding.enclosure_ids) ? defaultBinding.enclosure_ids.filter(Boolean) : [],
      pool_names: Array.isArray(rawView?.binding?.pool_names) ? rawView.binding.pool_names.filter(Boolean) : Array.isArray(defaultBinding.pool_names) ? defaultBinding.pool_names.filter(Boolean) : [],
      serials: Array.isArray(rawView?.binding?.serials) ? rawView.binding.serials.filter(Boolean) : Array.isArray(defaultBinding.serials) ? defaultBinding.serials.filter(Boolean) : [],
      pcie_addresses: Array.isArray(rawView?.binding?.pcie_addresses) ? rawView.binding.pcie_addresses.filter(Boolean) : Array.isArray(defaultBinding.pcie_addresses) ? defaultBinding.pcie_addresses.filter(Boolean) : [],
      device_names: Array.isArray(rawView?.binding?.device_names) ? rawView.binding.device_names.filter(Boolean) : Array.isArray(defaultBinding.device_names) ? defaultBinding.device_names.filter(Boolean) : [],
    };
    const slotLabels = normalizeSlotLabelMap(rawView?.layout_overrides?.slot_labels);
    const slotSizes = normalizeSlotSizeMap(rawView?.layout_overrides?.slot_sizes);
    const rawLabel = rawView?.label;
    const normalizedLabel =
      rawLabel === undefined || rawLabel === null
        ? String(template?.default_label || storageViewId)
        : String(rawLabel);
    return {
      id: storageViewId,
      label: normalizedLabel,
      kind: rawView?.kind || template?.kind || "manual",
      template_id: rawView?.template_id || template?.id || "manual-4",
      profile_id: rawView?.kind === "ses_enclosure" || rawView?.template_id === "ses-auto"
        ? (rawView?.profile_id || "")
        : "",
      enabled: rawView?.enabled !== false,
      order: Number(rawView?.order) || (index + 1) * 10,
      // Generated by admin for a system with no saved views; never saved as is.
      generated: rawView?.generated === true,
      render,
      binding,
      layout_overrides:
        Object.keys(slotLabels).length || Object.keys(slotSizes).length
          ? { slot_labels: slotLabels, slot_sizes: slotSizes }
          : null,
    };
  }

  function normalizeStorageViews(rawViews) {
    const seenIds = new Set();
    return (Array.isArray(rawViews) ? rawViews : [])
      .map((storageView, index) => normalizeStorageView(storageView, index, seenIds))
      .sort((left, right) => (Number(left.order) || 0) - (Number(right.order) || 0));
  }

  function createStorageViewFromTemplate(templateId) {
    const template = getStorageViewTemplate(templateId) || state.storageViewTemplates[0] || null;
    if (!template) {
      return null;
    }
    const slotLabels = normalizeSlotLabelMap(template.default_slot_labels);
    // Platform-specific IDs (the AOC-SLG4-2H8M2 RAID members on ESXi) apply
    // only when the system being edited runs that platform (#951).
    const platformBinding = template.platform_binding_defaults?.[currentSetupPlatform()];
    return normalizeStorageView(
      {
        id: uniqueStorageViewId(template.default_id || template.label),
        label: template.default_label || template.label,
        kind: template.kind,
        template_id: template.id,
        enabled: true,
        order: nextStorageViewOrder(),
        render: template.default_render || {},
        binding: platformBinding || template.default_binding || {},
        layout_overrides: Object.keys(slotLabels).length ? { slot_labels: slotLabels, slot_sizes: {} } : null,
      },
      state.storageViews.length
    );
  }

  function syncStorageViewPlatformBindings() {
    // A view still on one of its template's starting bindings follows the
    // Platform field; a binding the operator edited is left alone (#951).
    let changed = false;
    const bindingKey = (storageView, binding) =>
      JSON.stringify(normalizeStorageView({ template_id: storageView.template_id, binding }).binding);
    state.storageViews.forEach((storageView) => {
      const template = getStorageViewTemplate(storageView?.template_id);
      const platformDefaults = template?.platform_binding_defaults || {};
      if (storageView?.generated || !Object.keys(platformDefaults).length) {
        return;
      }
      const startingKeys = [template.default_binding || {}, ...Object.values(platformDefaults)]
        .map((binding) => bindingKey(storageView, binding));
      const currentKey = bindingKey(storageView, storageView.binding);
      const wantedBinding = platformDefaults[currentSetupPlatform()] || template.default_binding || {};
      const wantedKey = bindingKey(storageView, wantedBinding);
      if (currentKey === wantedKey || !startingKeys.includes(currentKey)) {
        return;
      }
      storageView.binding = JSON.parse(wantedKey);
      changed = true;
    });
    return changed;
  }

  function existingSavedChassisView(profileId = "") {
    return state.storageViews.find(
      (storageView) => storageView.kind === "ses_enclosure" && String(storageView.profile_id || "") === String(profileId || "")
    ) || null;
  }

  function defaultChassisViewLabel(profile) {
    const baseLabel = String(profile?.panel_title || profile?.label || "Chassis").trim();
    if (!baseLabel) {
      return "Saved Chassis";
    }
    return baseLabel;
  }

  function createChassisStorageView(profileId) {
    const template = getStorageViewTemplate("ses-auto");
    const profile = getProfileById(profileId);
    if (!template || !profile) {
      return null;
    }
    const label = defaultChassisViewLabel(profile);
    return normalizeStorageView(
      {
        id: uniqueStorageViewId(label),
        label,
        kind: "ses_enclosure",
        template_id: template.id,
        profile_id: profile.id,
        enabled: true,
        order: nextStorageViewOrder(),
        render: template.default_render || {},
        binding: {
          ...(template.default_binding || {}),
          mode: "auto",
        },
      },
      state.storageViews.length
    );
  }

  function getSelectedStorageView() {
    return state.storageViews.find((storageView) => storageView.id === state.selectedStorageViewId) || null;
  }

  function ensureStorageViewSelection() {
    const selected = getSelectedStorageView();
    if (selected) {
      return selected;
    }
    state.selectedStorageViewId = state.storageViews[0]?.id || "";
    return getSelectedStorageView();
  }

  function storageViewProfile(storageView, { fallbackToPinned = true } = {}) {
    const explicitProfile = getProfileById(storageView?.profile_id);
    if (explicitProfile) {
      return explicitProfile;
    }
    if (storageView?.kind === "ses_enclosure" && fallbackToPinned) {
      return previewProfile();
    }
    return null;
  }

  function buildStorageViewRows(storageView) {
    const template = getStorageViewTemplate(storageView?.template_id);
    const selectedProfile = storageViewProfile(storageView);
    if (storageView?.kind === "ses_enclosure" && selectedProfile) {
      return buildProfileRows(selectedProfile);
    }
    if (Array.isArray(template?.slot_layout) && template.slot_layout.length) {
      return template.slot_layout;
    }
    return buildSequentialLayout(template?.rows || 1, template?.columns || 1, template?.slot_count || 1);
  }

  function storageViewSlotLabel(storageView, slotValue) {
    const template = getStorageViewTemplate(storageView?.template_id);
    const selectedProfile = storageViewProfile(storageView);
    const overrides = storageView?.layout_overrides?.slot_labels || {};
    const templateLabels = template?.default_slot_labels || {};
    if (overrides[slotValue] || overrides[String(slotValue)]) {
      return overrides[slotValue] || overrides[String(slotValue)];
    }
    if (templateLabels[slotValue] || templateLabels[String(slotValue)]) {
      return templateLabels[slotValue] || templateLabels[String(slotValue)];
    }
    if (storageView?.kind === "ses_enclosure" && selectedProfile) {
      return String(Number(slotValue) + storageViewFirstBay(storageView)).padStart(2, "0");
    }
    return `Slot ${Number(slotValue) + 1}`;
  }

  // A saved chassis view draws the live shelf's bays, so it prints that shelf's
  // numbers (InventoryService._build_ses_storage_view_runtime). A layout that is
  // assigned by hand only, or a view with no known shelf, uses its own number.
  function storageViewFirstBay(storageView) {
    const profile = storageView?.kind === "ses_enclosure" ? storageViewProfile(storageView) : null;
    if (!profile) {
      return 1;
    }
    const live = new Set(profile.manual_mapping_only ? [] : currentLiveEnclosures()
      .filter((enclosure) => !String(enclosure?.id || "").startsWith("virtual-system:"))
      .map((enclosure) => firstBayOf(getProfileById(enclosure?.profile_id))));
    return live.size === 1 ? [...live][0] : firstBayOf(profile);
  }

  function storageViewSlotSize(storageView, slotValue) {
    const overrides = storageView?.layout_overrides?.slot_sizes || {};
    return overrides[slotValue] || overrides[String(slotValue)] || "2280";
  }

  function orderedStorageViewSlotIndices(storageView) {
    const rows = buildStorageViewRows(storageView);
    const visibleSlots = rows.flat().filter((slotValue) => Number.isInteger(slotValue));
    if (storageView?.kind === "ses_enclosure") {
      return visibleSlots;
    }
    return [...visibleSlots].sort((left, right) => Number(left) - Number(right));
  }

  function storageViewPreviewBindingValue(storageView, slotValue) {
    const orderedSlots = orderedStorageViewSlotIndices(storageView);
    const logicalIndex = orderedSlots.findIndex((candidate) => Number(candidate) === Number(slotValue));
    if (logicalIndex < 0) {
      return "";
    }
    // The page's order, saved_values() on the server: serials, then addresses, then names.
    const { serials, pcie_addresses: addresses, device_names: names } = storageView?.binding || {};
    return serials?.[logicalIndex] || addresses?.[logicalIndex] || names?.[logicalIndex] || "";
  }

  function collectStorageViewMeta(storageView) {
    const template = getStorageViewTemplate(storageView?.template_id);
    const selectedProfile = storageViewProfile(storageView);
    const previewRows = buildStorageViewRows(storageView);
    const visibleSlots = countSlots(previewRows);
    const profileChip = storageView?.kind === "ses_enclosure" && selectedProfile
      ? `profile: ${selectedProfile.label}${storageView?.profile_id ? "" : " (live fallback)"}`
      : null;
    const targetNode = storageView?.binding?.target_system_id
      ? (haTargetOptions().find((node) => node.system_id === storageView.binding.target_system_id)?.label || storageView.binding.target_system_id)
      : null;
    return [
      storageView ? storageViewKindLabel(storageView) : null,
      template?.label || null,
      `${visibleSlots} slots`,
      storageView?.binding?.mode ? `binding: ${storageView.binding.mode}` : null,
      targetNode ? `target: ${targetNode}` : null,
      profileChip,
      storageView?.kind === "nvme_carrier"
        ? (storageView?.template_id === "aoc-slg4-2h8m2-2" ? "M2-1 lower / M2-2 upper" : "slot 1 nearest PCIe edge")
        : null,
      template?.supports_auto_discovery ? "auto-discovery" : null,
      template?.supports_led ? "LED capable" : null,
    ].filter(Boolean);
  }

  function isSatadomBootTemplate(storageView) {
    return storageView?.kind === "boot_devices" && storageView?.template_id === "satadom-pair-2";
  }

  function buildStorageViewPreviewCell(storageView, slotValue) {
    const slotLabel = storageViewSlotLabel(storageView, slotValue);
    const slotSize = storageViewSlotSize(storageView, slotValue);
    const bindingValue = storageViewPreviewBindingValue(storageView, slotValue);
    const printedNumber = Number(slotValue) + storageViewFirstBay(storageView);
    if (storageView?.kind === "nvme_carrier") {
      return `
        <div class="profile-preview-cell">
          <div class="storage-view-device storage-view-device--nvme" data-slot-size="${escapeHtml(slotSize)}">
            <div class="storage-view-device-content">
              <span class="storage-view-preview-slot-label">${escapeHtml(slotLabel)}</span>
              <span class="storage-view-preview-slot-index">${escapeHtml(slotSize)}</span>
              <span class="storage-view-binding-summary">${escapeHtml(bindingValue || "Unbound preview slot")}</span>
            </div>
          </div>
        </div>
      `;
    }
    if (storageView?.kind === "boot_devices") {
      if (!isSatadomBootTemplate(storageView)) {
        return `
          <div class="profile-preview-cell">
            <div class="storage-view-device storage-view-device--boot-media">
              <span class="storage-view-device-boot-chip storage-view-device-boot-chip--large" aria-hidden="true"></span>
              <span class="storage-view-device-boot-chip storage-view-device-boot-chip--small" aria-hidden="true"></span>
              <span class="storage-view-device-boot-connector" aria-hidden="true"></span>
              <div class="storage-view-device-content storage-view-device-content--boot-media">
                <div class="storage-view-device-label-plate storage-view-device-label-plate--boot-media">
                  <span class="storage-view-preview-slot-label">${escapeHtml(slotLabel)}</span>
                  <span class="storage-view-preview-slot-index">slot ${escapeHtml(String(printedNumber))}</span>
                </div>
                <span class="storage-view-binding-summary">${escapeHtml(bindingValue || "/dev/boot")}</span>
              </div>
            </div>
          </div>
        `;
      }
      return `
        <div class="profile-preview-cell">
          <div class="storage-view-device storage-view-device--satadom">
            <div class="storage-view-device-photo-wrap" aria-hidden="true">
              <img class="storage-view-device-photo" src="/static/images/satadom-ml-3ie3-v2.png" alt="" loading="lazy" decoding="async">
            </div>
            <div class="storage-view-device-content storage-view-device-content--satadom">
              <div class="storage-view-device-label-plate">
                <span class="storage-view-preview-slot-label">${escapeHtml(slotLabel)}</span>
                <span class="storage-view-preview-slot-index">slot ${escapeHtml(String(printedNumber))}</span>
              </div>
              <span class="storage-view-binding-summary">${escapeHtml(bindingValue || "Unbound preview slot")}</span>
            </div>
          </div>
        </div>
      `;
    }
    return `
      <div class="profile-preview-cell">
        <span class="storage-view-preview-slot-label">${escapeHtml(slotLabel)}</span>
        <span class="storage-view-preview-slot-index">slot ${escapeHtml(String(printedNumber))}</span>
        ${bindingValue ? `<span class="storage-view-binding-summary">${escapeHtml(bindingValue)}</span>` : ""}
      </div>
    `;
  }

  function orderedAdminViewEntries(enclosures, storageViews, savedOrder = [], automaticOrder = []) {
    const entries = [
      ...enclosures.map((enclosure) => ({
        key: `enclosure:${enclosure.id}`,
        kind: "Enclosure",
        label: enclosure.label || enclosure.id,
      })),
      ...storageViews
        .filter((view) => view.enabled !== false && view.render?.show_in_main_ui !== false)
        .map((view) => ({
          key: `view:${view.id}`,
          kind: "Storage view",
          label: view.label || view.id,
        })),
    ];
    const byKey = new Map(entries.map((entry) => [entry.key, entry]));
    const ordered = [];
    const added = new Set();
    // Saved keys first, then the main page's automatic order, then anything left.
    [...savedOrder, ...(automaticOrder || [])].forEach((key) => {
      const entry = byKey.get(key);
      if (!entry || added.has(key)) return;
      ordered.push(entry);
      added.add(key);
    });
    entries.forEach((entry) => {
      if (added.has(entry.key)) return;
      ordered.push(entry);
      added.add(entry.key);
    });
    return ordered;
  }

  function moveAdminViewOrder(entries, key, direction, savedOrder = []) {
    const keys = entries.map((entry) => entry.key);
    const index = keys.indexOf(key);
    const target = index + direction;
    if (index < 0 || target < 0 || target >= keys.length) return keys;
    [keys[index], keys[target]] = [keys[target], keys[index]];
    if (!Array.isArray(savedOrder) || savedOrder.length === 0) {
      return keys;
    }
    const visibleKeys = new Set(keys);
    const merged = [];
    const added = new Set();
    let nextVisibleIndex = 0;
    savedOrder.forEach((savedKey) => {
      const mergedKey = visibleKeys.has(savedKey) ? keys[nextVisibleIndex++] : savedKey;
      if (!mergedKey || added.has(mergedKey)) return;
      merged.push(mergedKey);
      added.add(mergedKey);
    });
    keys.forEach((visibleKey) => {
      if (added.has(visibleKey)) return;
      merged.push(visibleKey);
      added.add(visibleKey);
    });
    return merged;
  }

  // A copy can't show the old system's shelves, so it doesn't save them either.
  function draftViewOrder() {
    const saved = Array.isArray(state.viewOrder) ? state.viewOrder : [];
    return saved.filter((key) => !state.loadedSystemId || isEditingLoadedSystem() || !key.startsWith("enclosure:"));
  }

  function renderViewOrderEditor() {
    if (!elements.setupViewOrderList) return;
    const savedOrder = draftViewOrder();
    const automaticOrder = currentAutomaticViewOrder();
    const entries = orderedAdminViewEntries(
      currentLiveEnclosures(),
      state.storageViews,
      savedOrder,
      automaticOrder || [],
    );
    // Without a saved order the list is only meaningful once the automatic
    // order has loaded; discovery order is not what the main page opens.
    const movable = savedOrder.length > 0 || Array.isArray(automaticOrder);
    if (elements.setupViewOrderStatus) {
      elements.setupViewOrderStatus.textContent = savedOrder.length
        ? "Custom order. The first available entry opens by default."
        : movable
          ? "Automatic order: most occupied disks first; enclosures win ties."
          : "Automatic order: most occupied disks first. You can reorder once live enclosures load.";
    }
    if (elements.setupViewOrderResetButton) {
      elements.setupViewOrderResetButton.disabled = savedOrder.length === 0;
    }
    elements.setupViewOrderList.innerHTML = entries.length
      ? entries.map((entry, index) => `
          <div class="view-order-row" data-view-order-entry="${escapeHtml(entry.key)}">
            <span class="view-order-position" aria-hidden="true">${index + 1}</span>
            <span class="view-order-label"><strong>${escapeHtml(entry.label)}</strong><small>${escapeHtml(entry.kind)}</small></span>
            <span class="view-order-actions">
              <button type="button" class="button secondary small" data-view-order-action="up" data-view-order-key="${escapeHtml(entry.key)}" aria-label="Move ${escapeHtml(entry.label)} up"${!movable || index === 0 ? " disabled" : ""}>Up</button>
              <button type="button" class="button secondary small" data-view-order-action="down" data-view-order-key="${escapeHtml(entry.key)}" aria-label="Move ${escapeHtml(entry.label)} down"${!movable || index === entries.length - 1 ? " disabled" : ""}>Down</button>
            </span>
          </div>
        `).join("")
      : '<p class="subtle action-note">Live enclosures and enabled storage views appear here.</p>';
  }

  function renderStorageViewList() {
    renderViewOrderEditor();
    if (!elements.setupStorageViewList || !elements.setupStorageViewCount) {
      return;
    }
    ensureStorageViewSelection();
    elements.setupStorageViewCount.textContent = `${state.storageViews.length} view${state.storageViews.length === 1 ? "" : "s"}`;
    elements.setupStorageViewList.innerHTML = state.storageViews
      .map((storageView) => {
        const template = getStorageViewTemplate(storageView.template_id);
        const classes = ["storage-view-card"];
        if (storageView.id === state.selectedStorageViewId) {
          classes.push("is-selected");
        }
        if (!storageView.enabled) {
          classes.push("is-disabled");
        }
        const summary = collectStorageViewMeta(storageView);
        return `
          <button class="${classes.join(" ")}" type="button" data-storage-view-id="${escapeHtml(storageView.id)}">
            <div class="storage-view-card-header">
              <div>
                <h4>${escapeHtml(storageView.label || storageView.id)}</h4>
                <p>${escapeHtml(template?.summary || "Storage view definition.")}</p>
              </div>
              <span class="badge">${escapeHtml(storageView.enabled ? "Enabled" : "Disabled")}</span>
            </div>
            <div class="profile-preview-meta">
              ${summary.map((item) => `<span class="meta-chip">${escapeHtml(item)}</span>`).join("")}
            </div>
          </button>
        `;
      })
      .join("");
  }

  const STORAGE_VIEW_FIELDS_BY_KIND = {
    ses_enclosure: ["profile", "enclosure_ids", "slot_labels"],
    nvme_carrier: ["binding_mode", "serials", "pcie_addresses", "device_names", "slot_labels", "slot_sizes"],
    boot_devices: ["binding_mode", "serials", "device_names", "slot_labels"],
    manual: ["binding_mode", "pool_names", "serials", "device_names", "slot_labels"],
  };

  function storageViewFieldsForKind(kind, { haTargetsAvailable = false } = {}) {
    const fields = STORAGE_VIEW_FIELDS_BY_KIND[kind] || STORAGE_VIEW_FIELDS_BY_KIND.manual;
    return haTargetsAvailable ? [...fields, "target_system"] : fields;
  }

  function syncStorageViewFieldVisibility(kind, options = {}) {
    const visible = new Set(storageViewFieldsForKind(kind, options));
    (elements.setupStorageViewEditor?.querySelectorAll?.("[data-storage-view-field]") || []).forEach((field) => {
      field.classList.toggle("hidden", !visible.has(field.dataset.storageViewField));
    });
  }

  function storageViewEditorValues() {
    return new Map(Array.from(
      elements.setupStorageViewEditor?.querySelectorAll("input, select, textarea") || [],
      (field) => [field, field.type === "checkbox" ? field.checked : field.value]
    ));
  }

  function syncStorageViewEditorFromState() {
    const storageView = ensureStorageViewSelection();
    if (!elements.setupStorageViewEditor || !elements.setupStorageViewEmpty || !elements.setupStorageViewTemplateBadge) {
      return;
    }
    state.storageViewEditorId = state.selectedStorageViewId;
    state.storageViewEditorGeneration = state.setupEditorGeneration;
    if (!storageView) {
      elements.setupStorageViewEditor.classList.add("hidden");
      elements.setupStorageViewEmpty.classList.remove("hidden");
      elements.setupStorageViewTemplateBadge.textContent = "No view selected";
      if (elements.setupStorageViewHelp) {
        elements.setupStorageViewHelp.textContent = storageViewAddHelpText();
      }
      return;
    }

    const template = getStorageViewTemplate(storageView.template_id);
    const selectedProfile = storageViewProfile(storageView, { fallbackToPinned: false });
    elements.setupStorageViewEditor.classList.remove("hidden");
    elements.setupStorageViewEmpty.classList.add("hidden");
    elements.setupStorageViewTemplateBadge.textContent = template?.label || storageView.template_id;
    if (elements.setupStorageViewLabel) {
      elements.setupStorageViewLabel.value = storageView.label || "";
    }
    if (elements.setupStorageViewId) {
      elements.setupStorageViewId.value = storageView.id || "";
    }
    if (elements.setupStorageViewTemplateSelect) {
      elements.setupStorageViewTemplateSelect.value = template?.id || state.storageViewTemplates[0]?.id || "";
    }
    if (elements.setupStorageViewProfile) {
      elements.setupStorageViewProfile.value = selectedProfile?.id || storageView.profile_id || "";
      elements.setupStorageViewProfile.disabled = storageView.kind !== "ses_enclosure" || !state.profiles.length;
    }
    const haTargetsAvailable = Boolean(
      currentSetupPlatform() === "quantastor"
      && Boolean(elements.setupHaEnabled?.checked)
      && storageView.kind !== "ses_enclosure"
      && haTargetOptions().length
    );
    if (elements.setupStorageViewTargetSystem) {
      elements.setupStorageViewTargetSystem.value = storageView.binding?.target_system_id || "";
      elements.setupStorageViewTargetSystem.disabled = !haTargetsAvailable;
    }
    syncStorageViewFieldVisibility(storageView.kind, { haTargetsAvailable });
    if (elements.setupStorageViewBindingMode) {
      elements.setupStorageViewBindingMode.value = storageView.binding?.mode || "auto";
    }
    if (elements.setupStorageViewOrder) {
      elements.setupStorageViewOrder.value = String(Number(storageView.order) || 10);
    }
    if (elements.setupStorageViewEnabled) {
      elements.setupStorageViewEnabled.checked = storageView.enabled !== false;
    }
    if (elements.setupStorageViewShowMain) {
      elements.setupStorageViewShowMain.checked = storageView.render?.show_in_main_ui !== false;
    }
    if (elements.setupStorageViewCollapsed) {
      elements.setupStorageViewCollapsed.checked = Boolean(storageView.render?.default_collapsed);
    }
    if (elements.setupStorageViewEnclosureIds) {
      elements.setupStorageViewEnclosureIds.value = serializeDelimitedLines(storageView.binding?.enclosure_ids);
    }
    if (elements.setupStorageViewPoolNames) {
      elements.setupStorageViewPoolNames.value = serializeDelimitedLines(storageView.binding?.pool_names);
    }
    if (elements.setupStorageViewSerials) {
      elements.setupStorageViewSerials.value = serializeDelimitedLines(storageView.binding?.serials);
    }
    if (elements.setupStorageViewPcieAddresses) {
      elements.setupStorageViewPcieAddresses.value = serializeDelimitedLines(storageView.binding?.pcie_addresses);
    }
    if (elements.setupStorageViewDeviceNames) {
      elements.setupStorageViewDeviceNames.value = serializeDelimitedLines(storageView.binding?.device_names);
    }
    const firstBay = storageViewFirstBay(storageView);
    state.storageViewEditorFirstBay = firstBay;
    if (elements.setupStorageViewSlotLabels) {
      elements.setupStorageViewSlotLabels.value = serializeSlotLabelsText(storageView.layout_overrides?.slot_labels, firstBay);
    }
    if (elements.setupStorageViewSlotSizes) {
      elements.setupStorageViewSlotSizes.value = serializeSlotSizesText(storageView.layout_overrides?.slot_sizes, firstBay);
      elements.setupStorageViewSlotSizes.disabled = storageView.kind !== "nvme_carrier";
    }
    setNote(elements.setupStorageViewBaysNote, describeBaysOutsideView(
      [
        ...Object.keys(storageView.layout_overrides?.slot_labels || {}),
        ...Object.keys((storageView.kind === "nvme_carrier" && storageView.layout_overrides?.slot_sizes) || {}),
      ],
      storageView.kind === "ses_enclosure" && !selectedProfile ? null : orderedStorageViewSlotIndices(storageView),
      firstBay
    ));
    if (elements.setupStorageViewHelp) {
      elements.setupStorageViewHelp.textContent = storageViewAddHelpText();
    }
    if (elements.setupStorageViewEditorHelp) {
      const duplicateLiveEnclosures = storageView.kind === "ses_enclosure"
        ? liveEnclosureMatchesForProfile(storageView.profile_id)
        : [];
      const targetNode = haTargetOptions().find((node) => node.system_id === storageView.binding?.target_system_id)?.label
        || storageView.binding?.target_system_id
        || "";
      const notes = [template?.summary, template?.notes].filter(Boolean).join(" ");
      elements.setupStorageViewEditorHelp.textContent = storageView.kind === "ses_enclosure"
        ? (duplicateLiveEnclosures.length
          ? `${duplicateLiveEnclosures.map((enclosure) => enclosure.label).join(", ")} already ${duplicateLiveEnclosures.length === 1 ? "shows" : "show"} on the main page; keep this view only if you want a fixed copy as well.`
          : storageView.profile_id
            ? notes
            : "Pick a chassis layout to give this view a fixed shape.")
        : (targetNode ? `${notes} Drives are matched on ${targetNode}.` : notes);
    }
    if (elements.setupStorageViewMoveUpButton) {
      elements.setupStorageViewMoveUpButton.disabled = state.storageViews[0]?.id === storageView.id;
    }
    if (elements.setupStorageViewMoveDownButton) {
      elements.setupStorageViewMoveDownButton.disabled = state.storageViews[state.storageViews.length - 1]?.id === storageView.id;
    }
    state.storageViewEditorValues = storageViewEditorValues();
  }

  function renderStorageViewPreview() {
    const storageView = ensureStorageViewSelection();
    if (
      !elements.setupStorageViewPreviewSummary
      || !elements.setupStorageViewPreviewGrid
      || !elements.setupStorageViewPreviewMeta
      || !elements.setupStorageViewKindBadge
    ) {
      return;
    }
    if (!storageView) {
      elements.setupStorageViewKindBadge.textContent = "No view";
      elements.setupStorageViewPreviewSummary.textContent = "Add a storage view to see its template preview here.";
      elements.setupStorageViewPreviewGrid.innerHTML = "";
      elements.setupStorageViewPreviewMeta.innerHTML = "";
      clearProfilePreviewGeometry(elements.setupStorageViewPreviewGrid);
      return;
    }

    const template = getStorageViewTemplate(storageView.template_id);
    const selectedProfile = storageViewProfile(storageView);
    const previewRows = buildStorageViewRows(storageView);
    const columnCount = Math.max(1, ...previewRows.map((row) => (Array.isArray(row) ? row.length : 0)));
    const usesProfileGeometry = storageView.kind === "ses_enclosure" && Boolean(selectedProfile);
    elements.setupStorageViewKindBadge.textContent = storageViewKindLabel(storageView);
    elements.setupStorageViewPreviewSummary.textContent =
      storageView.kind === "ses_enclosure" && selectedProfile
        ? (storageView.profile_id
          ? `Using the saved chassis layout ${selectedProfile.label} as the preview shape for this saved chassis view.`
          : `Using the current live profile ${selectedProfile.label} as the preview shape until this saved chassis view pins its own layout.`)
        : template?.summary || "Storage view preview for the selected template.";
    elements.setupStorageViewPreviewGrid.classList.toggle("is-nvme-carrier", storageView.kind === "nvme_carrier");
    elements.setupStorageViewPreviewGrid.classList.toggle("is-boot-device", storageView.kind === "boot_devices");
    elements.setupStorageViewPreviewGrid.classList.toggle("is-satadom", isSatadomBootTemplate(storageView));
    if (usesProfileGeometry) {
      elements.setupStorageViewPreviewGrid.style.gridTemplateColumns = "";
      applyProfilePreviewGeometry(
        elements.setupStorageViewPreviewGrid,
        buildProfilePreviewGeometry(selectedProfile, previewRows, columnCount)
      );
      elements.setupStorageViewPreviewGrid.innerHTML = renderProfilePreviewCells(previewRows, columnCount, {
        profile: selectedProfile,
        cellRenderer: (slotValue) => {
          if (slotValue === null || slotValue === undefined) {
            return defaultProfilePreviewCell(slotValue);
          }
          return buildStorageViewPreviewCell(storageView, slotValue);
        },
      });
    } else {
      clearProfilePreviewGeometry(elements.setupStorageViewPreviewGrid);
      elements.setupStorageViewPreviewGrid.style.gridTemplateColumns = `repeat(${columnCount}, minmax(0, 1fr))`;
      elements.setupStorageViewPreviewGrid.innerHTML = previewRows
        .flat()
        .map((slotValue) => {
          if (slotValue === null || slotValue === undefined) {
            return '<div class="profile-preview-cell is-gap">Gap</div>';
          }
          return buildStorageViewPreviewCell(storageView, slotValue);
        })
        .join("");
    }
    elements.setupStorageViewPreviewMeta.innerHTML = collectStorageViewMeta(storageView)
      .map((item) => `<span class="meta-chip">${escapeHtml(item)}</span>`)
      .join("");
  }

  function requestRenderFrame(callback) {
    return typeof requestAnimationFrame === "function" ? requestAnimationFrame(callback) : setTimeout(callback, 0);
  }

  function cancelRenderFrame(frameId) {
    if (typeof cancelAnimationFrame === "function") {
      cancelAnimationFrame(frameId);
    } else {
      clearTimeout(frameId);
    }
  }

  function scheduleStorageViewRender({ full = true } = {}) {
    // Loading a system, switching views, and both inventory fetches all ask for a render;
    // collapse them into one paint per animation frame instead of rebuilding the panel each time.
    state.storageViewRenderFull = Boolean(state.storageViewRenderFull) || full;
    if (state.storageViewRenderFrameId != null) {
      return;
    }
    state.storageViewRenderFrameId = requestRenderFrame(flushStorageViewRender);
  }

  function flushStorageViewRender() {
    if (state.storageViewRenderFrameId == null) {
      return;
    }
    cancelRenderFrame(state.storageViewRenderFrameId);
    state.storageViewRenderFrameId = null;
    const full = Boolean(state.storageViewRenderFull);
    state.storageViewRenderFull = false;
    if (full) {
      renderStorageViewsNow();
    } else {
      renderStorageViewCandidates();
    }
  }

  function renderStorageViews() {
    // Invalidate on the selection change, not the next paint. A -> B -> A in
    // one frame must not revive the first visit's pending request or hints.
    if (state.storageViewCandidatesRequestScope
      && state.storageViewCandidatesRequestScope !== currentStorageViewCandidateScope()) {
      resetStorageViewCandidateState();
    }
    scheduleStorageViewRender({ full: true });
  }

  function renderStorageViewsNow() {
    renderStorageViewTemplateOptions();
    renderStorageViewList();
    syncStorageViewEditorFromState();
    renderStorageViewPreview();
    renderStorageViewCandidates();
  }

  function replaceStorageViewState(rawViews, preferredId = "") {
    state.storageViews = normalizeStorageViews(rawViews);
    state.selectedStorageViewId = preferredId || state.storageViews[0]?.id || "";
    if (!state.storageViews.some((storageView) => storageView.id === state.selectedStorageViewId)) {
      state.selectedStorageViewId = state.storageViews[0]?.id || "";
    }
    renderStorageViews();
  }

  function adoptGeneratedStorageViews() {
    // Admin shows generated views for a system with no saved views, and Save
    // leaves them out so they keep following the system layout. Once the user
    // changes the set they become the user's saved views, still unpinned (#953).
    state.storageViews.forEach((storageView) => {
      storageView.generated = false;
    });
  }

  function updateSelectedStorageView(mutator) {
    const selected = getSelectedStorageView();
    if (!selected) {
      return;
    }
    adoptGeneratedStorageViews();
    const preferredId = mutator(selected) || selected.id || state.selectedStorageViewId;
    state.setupDirty = true;
    state.setupDraftRevision = (state.setupDraftRevision || 0) + 1;
    state.storageViews = normalizeStorageViews(state.storageViews);
    state.selectedStorageViewId =
      state.storageViews.find((storageView) => storageView.id === preferredId)?.id
      || state.storageViews[0]?.id
      || "";
    renderStorageViews();
  }

  function saveStorageViewEditorToState() {
    // Preserve only fresh DOM edits, not stale fields awaiting a model paint
    // (candidate additions and platform bindings can update this same owner).
    // A genuine view/system switch still replaces all of the old owner's DOM.
    const sameEditor = state.storageViewEditorId === state.selectedStorageViewId
      && state.storageViewEditorGeneration === state.setupEditorGeneration;
    const edits = sameEditor ? Array.from(storageViewEditorValues()).filter(
      ([field, value]) => state.storageViewEditorValues?.has(field)
        && state.storageViewEditorValues.get(field) !== value
    ) : [];
    const typedFirstBay = state.storageViewEditorFirstBay;
    flushStorageViewRender();
    // The pending paint can bring another first bay number; the typed lines follow it.
    const moved = state.storageViewEditorFirstBay - typedFirstBay;
    edits.forEach(([field, value]) => {
      if (field.type === "checkbox") field.checked = value;
      else if (moved && [elements.setupStorageViewSlotLabels, elements.setupStorageViewSlotSizes].includes(field)) {
        field.value = value.replace(/^\s*-?\d+/gm, (bay) => String(Number(bay) + moved));
      }
      else field.value = value;
    });
    updateSelectedStorageView((storageView) => {
      const previousId = storageView.id;
      const editedLabel = String(elements.setupStorageViewLabel?.value || "");
      storageView.label = editedLabel;
      storageView.id = uniqueStorageViewId(elements.setupStorageViewId?.value?.trim() || storageView.label, previousId);
      if (storageView.id !== previousId && Array.isArray(state.viewOrder)) {
        const previousKey = `view:${previousId}`;
        const nextKey = `view:${storageView.id}`;
        state.viewOrder = state.viewOrder.map((entry) => (entry === previousKey ? nextKey : entry));
      }
      storageView.template_id = elements.setupStorageViewTemplateSelect?.value || storageView.template_id;
      storageView.kind = getStorageViewTemplate(storageView.template_id)?.kind || storageView.kind || "manual";
      storageView.profile_id = storageView.kind === "ses_enclosure"
        ? (elements.setupStorageViewProfile?.value || "")
        : "";
      storageView.order = Number(elements.setupStorageViewOrder?.value) || storageView.order || nextStorageViewOrder();
      storageView.enabled = Boolean(elements.setupStorageViewEnabled?.checked);
      storageView.render = {
        show_in_main_ui: Boolean(elements.setupStorageViewShowMain?.checked),
        show_in_admin_ui: storageView.render?.show_in_admin_ui !== false,
        default_collapsed: Boolean(elements.setupStorageViewCollapsed?.checked),
      };
      storageView.binding = {
        mode: elements.setupStorageViewBindingMode?.value || "auto",
        target_system_id: elements.setupStorageViewTargetSystem?.value || "",
        enclosure_ids: splitDelimitedLines(elements.setupStorageViewEnclosureIds?.value),
        pool_names: splitDelimitedLines(elements.setupStorageViewPoolNames?.value),
        serials: splitDelimitedLines(elements.setupStorageViewSerials?.value),
        pcie_addresses: splitDelimitedLines(elements.setupStorageViewPcieAddresses?.value),
        device_names: splitDelimitedLines(elements.setupStorageViewDeviceNames?.value),
      };
      const slotLabels = parseSlotLabelsText(elements.setupStorageViewSlotLabels?.value, state.storageViewEditorFirstBay);
      const slotSizes = parseSlotSizesText(elements.setupStorageViewSlotSizes?.value, state.storageViewEditorFirstBay);
      storageView.layout_overrides =
        Object.keys(slotLabels).length || Object.keys(slotSizes).length
          ? { slot_labels: slotLabels, slot_sizes: slotSizes }
          : null;
      return storageView.id;
    });
    // Renaming updates selection before its deferred paint. Further changes in
    // this task still belong to the editor that performed the rename.
    state.storageViewEditorId = state.selectedStorageViewId;
    state.storageViewEditorGeneration = state.setupEditorGeneration;
    // Consumed changes are no longer new input if another model update follows
    // before the next paint; rename ownership above advances at the same time.
    state.storageViewEditorValues = storageViewEditorValues();
  }

  // Only the loaded system, and only under its own ID: a changed ID is a new
  // system (#2002). The picker can name one that is not in this form (#2037).
  function currentStorageViewSystemId() {
    return isEditingLoadedSystem() ? getSystemById(state.loadedSystemId)?.id || "" : "";
  }

  function currentStorageViewTargetSystemId(storageView = getSelectedStorageView()) {
    if (currentSetupPlatform() !== "quantastor") {
      return "";
    }
    return String(storageView?.binding?.target_system_id || "").trim();
  }

  function resetLiveEnclosureState() {
    state.liveEnclosuresRequestSeq = (state.liveEnclosuresRequestSeq || 0) + 1;
    state.liveEnclosures = [];
    state.automaticViewOrder = null;
    state.automaticViewOrderSystemId = null;
    state.liveEnclosuresLoading = false;
    state.liveEnclosuresSystemId = null;
    state.liveEnclosuresError = null;
  }

  function currentStorageViewCandidateScope() {
    return JSON.stringify([
      currentStorageViewSystemId(), currentStorageViewTargetSystemId(),
      state.selectedStorageViewId || "", state.setupEditorGeneration || 0,
    ]);
  }

  function storageViewCandidatesReady() {
    return !state.storageViewCandidatesLoading
      && state.storageViewCandidatesScope === currentStorageViewCandidateScope();
  }

  function resetStorageViewCandidateState() {
    state.storageViewCandidatesRequestSeq = (state.storageViewCandidatesRequestSeq || 0) + 1;
    state.storageViewCandidates = [];
    state.storageViewCandidatesSystemId = null;
    state.storageViewCandidatesTargetSystemId = null;
    state.storageViewCandidatesScope = null;
    state.storageViewCandidatesRequestScope = null;
    state.storageViewCandidatesLoading = false;
    state.storageViewCandidatesError = null;
  }

  async function fetchLiveEnclosures({ force = false, quiet = false } = {}) {
    const systemId = currentStorageViewSystemId();
    if (!systemId) {
      resetLiveEnclosureState();
      renderStorageViews();
      return;
    }
    // A refresh keeps this system's enclosures; another system's never stay (#2002).
    if (state.liveEnclosuresSystemId !== systemId) resetLiveEnclosureState();
    const requestSeq = (state.liveEnclosuresRequestSeq || 0) + 1;
    state.liveEnclosuresRequestSeq = requestSeq;
    state.liveEnclosuresLoading = true;
    state.liveEnclosuresError = null;
    state.liveEnclosuresSystemId = systemId;
    renderStorageViews();
    try {
      const params = new URLSearchParams({ system_id: systemId });
      if (force) {
        params.set("force", "true");
      }
      const payload = await fetchJson(`/api/admin/storage-views/live-enclosures?${params.toString()}`);
      if (requestSeq !== state.liveEnclosuresRequestSeq) {
        // A newer request (fast system switch) owns the state now; drop this response.
        return;
      }
      if (payload.system_id && payload.system_id !== systemId) {
        throw new Error("Enclosure response does not match the selected system.");
      }
      state.liveEnclosures = Array.isArray(payload.enclosures) ? payload.enclosures : [];
      state.automaticViewOrder = Array.isArray(payload.automatic_view_order) ? payload.automatic_view_order : null;
      state.automaticViewOrderSystemId = systemId;
      if (!quiet) {
        setBanner(`Loaded ${state.liveEnclosures.length} discovered live enclosure${state.liveEnclosures.length === 1 ? "" : "s"} for ${state.liveEnclosuresSystemId}.`, "success");
      }
    } catch (error) {
      if (requestSeq !== state.liveEnclosuresRequestSeq) {
        return;
      }
      state.liveEnclosures = [];
      state.automaticViewOrder = null;
      state.automaticViewOrderSystemId = null;
      state.liveEnclosuresSystemId = systemId;
      state.liveEnclosuresError = error.message || String(error);
      if (!quiet) {
        setBanner(`Unable to inspect live enclosures: ${error.message || error}`, "error");
      }
    } finally {
      if (requestSeq === state.liveEnclosuresRequestSeq) {
        state.liveEnclosuresLoading = false;
        renderStorageViews();
      }
    }
  }

  function candidateBindingAlreadyAttached(candidate, storageView = getSelectedStorageView()) {
    if (!candidate || !storageView
      || currentStorageViewTargetSystemId(storageView) !== state.storageViewCandidatesTargetSystemId) {
      return false;
    }
    const recommended = candidate.recommended_binding || {};
    const serials = new Set(Array.isArray(storageView.binding?.serials) ? storageView.binding.serials : []);
    const pcieAddresses = new Set(Array.isArray(storageView.binding?.pcie_addresses) ? storageView.binding.pcie_addresses : []);
    const deviceNames = new Set(Array.isArray(storageView.binding?.device_names) ? storageView.binding.device_names : []);
    const serialsAttached = (recommended.serials || []).every((value) => serials.has(value));
    const pcieAttached = (recommended.pcie_addresses || []).every((value) => pcieAddresses.has(value));
    const devicesAttached = (recommended.device_names || []).every((value) => deviceNames.has(value));
    return serialsAttached && pcieAttached && devicesAttached;
  }

  function storageViewCandidateOwner(candidate) {
    return state.storageViews.find((storageView) => candidateBindingAlreadyAttached(candidate, storageView)) || null;
  }

  function visibleStorageViewCandidates(storageView = getSelectedStorageView()) {
    if (!storageView || !storageViewCandidatesReady()) {
      return [];
    }
    return state.storageViewCandidates.filter((candidate) => {
      const owner = storageViewCandidateOwner(candidate);
      return !owner || owner.id === storageView.id;
    });
  }

  function mergeDistinctValues(existingValues, additionalValues) {
    return Array.from(new Set([...(Array.isArray(existingValues) ? existingValues : []), ...(Array.isArray(additionalValues) ? additionalValues : [])].filter(Boolean)));
  }

  function applyStorageViewCandidate(candidate) {
    if (!candidate || !storageViewCandidatesReady() || !visibleStorageViewCandidates().includes(candidate)) {
      return;
    }
    updateSelectedStorageView((storageView) => {
      const recommended = candidate.recommended_binding || {};
      storageView.binding = {
        ...storageView.binding,
        mode: storageView.binding?.mode === "auto" ? "hybrid" : (storageView.binding?.mode || "hybrid"),
        serials: mergeDistinctValues(storageView.binding?.serials, recommended.serials),
        pcie_addresses: mergeDistinctValues(storageView.binding?.pcie_addresses, recommended.pcie_addresses),
        device_names: mergeDistinctValues(storageView.binding?.device_names, recommended.device_names),
      };
    });
  }

  function applyAllStorageViewCandidates() {
    if (!storageViewCandidatesReady()) {
      return;
    }
    const selectedStorageView = getSelectedStorageView();
    if (!selectedStorageView) {
      setBanner("Select a storage view first so the candidate bindings know where to land.", "error");
      return;
    }
    const availableCandidates = visibleStorageViewCandidates(selectedStorageView);
    if (!availableCandidates.length) {
      setBanner("No unmapped inventory candidates are loaded yet.", "error");
      return;
    }
    availableCandidates.forEach((candidate) => {
      if (!candidateBindingAlreadyAttached(candidate, selectedStorageView)) {
        applyStorageViewCandidate(candidate);
      }
    });
    setBanner(`Added ${availableCandidates.length} unmapped inventory candidates to ${selectedStorageView.label}.`, "success");
  }

  function candidateBusLabel(bus) {
    // TrueNAS reports bus "UNKNOWN" for NVMe; alone it reads like a health state (#952).
    const value = String(bus || "").trim();
    return value && value.toLowerCase() !== "unknown" ? value : null;
  }

  function renderStorageViewCandidates() {
    if (!elements.setupStorageViewCandidatesList || !elements.setupStorageViewCandidatesHelp || !elements.setupStorageViewCandidatesAddAllButton) {
      return;
    }
    const selectedStorageView = getSelectedStorageView();
    const systemId = currentStorageViewSystemId();
    const targetSystemId = currentStorageViewTargetSystemId(selectedStorageView);
    const targetLabel = haTargetOptions().find((node) => node.system_id === targetSystemId)?.label || targetSystemId;
    // All view-selection paths converge here, including add/remove/duplicate.
    // Action guards compare the scope synchronously, before this queued paint.
    if (systemId && selectedStorageView && state.storageViewCandidatesRequestScope !== currentStorageViewCandidateScope()) {
      void fetchStorageViewCandidates({ quiet: true });
    }
    const availableCandidates = visibleStorageViewCandidates(selectedStorageView);
    const claimedElsewhereCount = storageViewCandidatesReady()
      ? state.storageViewCandidates.length - availableCandidates.length : 0;
    elements.setupStorageViewCandidatesAddAllButton.disabled =
      !selectedStorageView || !availableCandidates.some((candidate) => !candidateBindingAlreadyAttached(candidate, selectedStorageView));
    const where = `${systemId}${targetLabel ? ` (${targetLabel})` : ""}`;
    if (!selectedStorageView) {
      elements.setupStorageViewCandidatesHelp.textContent = "Select a view first.";
      elements.setupStorageViewCandidatesList.innerHTML = "";
      return;
    }
    if (!systemId) {
      elements.setupStorageViewCandidatesHelp.textContent = "Save this system or open a saved one first, so its drives can be listed.";
      elements.setupStorageViewCandidatesList.innerHTML = "";
      return;
    }
    if (state.storageViewCandidatesLoading) {
      elements.setupStorageViewCandidatesHelp.textContent = `Checking what ${where} already shows...`;
      elements.setupStorageViewCandidatesList.innerHTML = "";
      return;
    }
    // A failed discovery for this view is not an empty result (#1033).
    if (state.storageViewCandidatesError && state.storageViewCandidatesRequestScope === currentStorageViewCandidateScope()) {
      const reason = String(state.storageViewCandidatesError).trim().replace(/[.\s]+$/, "");
      elements.setupStorageViewCandidatesHelp.textContent =
        `Could not list the drives on ${where}${reason ? `: ${reason}.` : "."} Use Refresh to try again.`;
      elements.setupStorageViewCandidatesList.innerHTML = "";
      return;
    }
    if (!availableCandidates.length) {
      elements.setupStorageViewCandidatesHelp.textContent = claimedElsewhereCount > 0
        ? "Every unassigned drive is already in another view."
        : `No unassigned drives on ${where}.`;
      elements.setupStorageViewCandidatesList.innerHTML = "";
      return;
    }
    // The list also holds drives this view already shows, marked Attached (#952).
    elements.setupStorageViewCandidatesHelp.textContent = `Drives on ${where} that are not in a chassis bay or another view:`;
    elements.setupStorageViewCandidatesList.innerHTML = availableCandidates
      .map((candidate) => {
        const attached = candidateBindingAlreadyAttached(candidate, selectedStorageView);
        const deviceSummary = Array.isArray(candidate.device_names) && candidate.device_names.length
          ? candidate.device_names.join(", ")
          : "No device names surfaced";
        return `
          <article class="storage-view-candidate-card${attached ? " is-attached" : ""}">
            <div class="storage-view-candidate-header">
              <div>
                <h5>${escapeHtml(candidate.label || candidate.candidate_id || "Inventory candidate")}</h5>
                <p>${escapeHtml(candidate.description || "Live unmapped inventory candidate.")}</p>
              </div>
              <span class="badge">${attached ? "Attached" : "Unmapped"}</span>
            </div>
            <div class="storage-view-candidate-body">
              <div class="profile-preview-meta">
                ${[
                  candidate.serial ? `serial ${candidate.serial}` : null,
                  candidate.pool_name ? `pool ${candidate.pool_name}` : null,
                  candidate.transport_address ? candidate.transport_address : null,
                  candidateBusLabel(candidate.bus),
                ].filter(Boolean).map((item) => `<span class="meta-chip">${escapeHtml(item)}</span>`).join("")}
              </div>
              <p>${escapeHtml(deviceSummary)}</p>
            </div>
            <div class="storage-view-candidate-actions">
              <button class="button secondary small" type="button" data-storage-view-candidate-id="${escapeHtml(candidate.candidate_id || "")}" ${attached ? "disabled" : ""}>${attached ? "Already Added" : "Add Hints"}</button>
            </div>
          </article>
        `;
      })
      .join("");
  }

  async function fetchStorageViewCandidates({ force = false, quiet = false } = {}) {
    const systemId = currentStorageViewSystemId();
    const targetSystemId = currentStorageViewTargetSystemId();
    if (!systemId) {
      resetStorageViewCandidateState();
      scheduleStorageViewRender({ full: false });
      return;
    }
    const requestSeq = (state.storageViewCandidatesRequestSeq || 0) + 1;
    const scope = currentStorageViewCandidateScope();
    const ownsRequest = () => requestSeq === state.storageViewCandidatesRequestSeq
      && scope === currentStorageViewCandidateScope();
    state.storageViewCandidatesRequestSeq = requestSeq;
    state.storageViewCandidatesRequestScope = scope;
    state.storageViewCandidatesScope = null;
    state.storageViewCandidates = [];
    state.storageViewCandidatesLoading = true;
    state.storageViewCandidatesError = null;
    scheduleStorageViewRender({ full: false });
    try {
      const params = new URLSearchParams({ system_id: systemId });
      if (targetSystemId) {
        params.set("target_system_id", targetSystemId);
      }
      if (force) {
        params.set("force", "true");
      }
      const payload = await fetchJson(`/api/admin/storage-views/candidates?${params.toString()}`);
      if (!ownsRequest()) {
        return;
      }
      if (payload.system_id && payload.system_id !== systemId) {
        throw new Error("Candidate response does not match the selected system.");
      }
      state.storageViewCandidates = Array.isArray(payload.candidates) ? payload.candidates : [];
      state.storageViewCandidatesSystemId = systemId;
      state.storageViewCandidatesTargetSystemId = targetSystemId;
      state.storageViewCandidatesScope = scope;
      if (!quiet) {
        const targetSuffix = targetSystemId ? ` targeting ${targetSystemId}` : "";
        setBanner(`Loaded ${state.storageViewCandidates.length} unmapped inventory candidate${state.storageViewCandidates.length === 1 ? "" : "s"} for ${state.storageViewCandidatesSystemId}${targetSuffix}.`, "success");
      }
    } catch (error) {
      if (!ownsRequest()) {
        return;
      }
      state.storageViewCandidates = [];
      state.storageViewCandidatesSystemId = systemId;
      state.storageViewCandidatesError = error?.message || String(error);
      if (!quiet) {
        setBanner(`Unable to load unmapped inventory candidates: ${error.message || error}`, "error");
      }
    } finally {
      if (ownsRequest()) {
        state.storageViewCandidatesLoading = false;
        scheduleStorageViewRender({ full: false });
      }
    }
  }

  function addStorageView(templateId) {
    const profileId = storageViewAddProfileId(templateId);
    if (profileId) {
      const existingView = existingSavedChassisView(profileId);
      if (existingView) {
        state.selectedStorageViewId = existingView.id;
        renderStorageViews();
        setBanner(`Selected existing saved chassis view ${existingView.label}.`, "success");
        return;
      }
      const duplicateLiveEnclosures = liveEnclosureMatchesForProfile(profileId);
      if (duplicateLiveEnclosures.length) {
        const labels = duplicateLiveEnclosures.map((enclosure) => enclosure.label).join(", ");
        setBanner(`Skipped duplicate saved chassis view. ${labels} already auto-populate as discovered live enclosure${duplicateLiveEnclosures.length === 1 ? "" : "s"}.`, "info");
        renderStorageViews();
        return;
      }
    }

    const storageView = profileId
      ? createChassisStorageView(profileId)
      : createStorageViewFromTemplate(templateId);
    if (!storageView) {
      if (profileId) {
        setBanner("That saved chassis layout is not available right now.", "error");
      }
      return;
    }
    state.setupDirty = true;
    state.setupDraftRevision = (state.setupDraftRevision || 0) + 1;
    adoptGeneratedStorageViews();
    state.storageViews = normalizeStorageViews([...state.storageViews, storageView]);
    state.selectedStorageViewId = storageView.id;
    renderStorageViews();
    if (profileId) {
      const profile = getProfileById(profileId);
      setBanner(`Added saved chassis view ${storageView.label} from ${profile?.label || profileId}.`, "success");
    }
  }

  function deleteSelectedStorageView() {
    const selectedId = state.selectedStorageViewId;
    if (!selectedId) {
      return;
    }
    state.setupDirty = true;
    state.setupDraftRevision = (state.setupDraftRevision || 0) + 1;
    state.storageViews = state.storageViews.filter((storageView) => storageView.id !== selectedId);
    adoptGeneratedStorageViews();
    if (!state.storageViews.length) {
      // Without this marker the next load would generate Primary Chassis again.
      state.autoStorageViews = false;
    }
    if (Array.isArray(state.viewOrder)) {
      state.viewOrder = state.viewOrder.filter((entry) => entry !== `view:${selectedId}`);
    }
    state.selectedStorageViewId = state.storageViews[0]?.id || "";
    renderStorageViews();
  }

  function duplicateSelectedStorageView() {
    const selected = getSelectedStorageView();
    if (!selected) {
      return;
    }
    adoptGeneratedStorageViews();
    const duplicated = cloneStorageView(selected);
    duplicated.id = uniqueStorageViewId(`${selected.id}-copy`);
    duplicated.label = `${selected.label} Copy`;
    duplicated.order = nextStorageViewOrder();
    state.setupDirty = true;
    state.setupDraftRevision = (state.setupDraftRevision || 0) + 1;
    state.storageViews = normalizeStorageViews([...state.storageViews, duplicated]);
    state.selectedStorageViewId = duplicated.id;
    renderStorageViews();
  }

  function moveSelectedStorageView(direction) {
    const selected = getSelectedStorageView();
    if (!selected) {
      return;
    }
    const ordered = [...state.storageViews].sort((left, right) => (Number(left.order) || 0) - (Number(right.order) || 0));
    const currentIndex = ordered.findIndex((storageView) => storageView.id === selected.id);
    if (currentIndex < 0) {
      return;
    }
    const targetIndex = currentIndex + direction;
    if (targetIndex < 0 || targetIndex >= ordered.length) {
      return;
    }
    // Views that share an order value cannot be swapped by value. Space them
    // out first, keeping the order shown, so the move takes effect (#1034).
    if (new Set(ordered.map((storageView) => Number(storageView.order) || 0)).size !== ordered.length) {
      ordered.forEach((storageView, index) => {
        storageView.order = (index + 1) * 10;
      });
    }
    const currentOrder = ordered[currentIndex].order;
    ordered[currentIndex].order = ordered[targetIndex].order;
    ordered[targetIndex].order = currentOrder;
    adoptGeneratedStorageViews();
    state.setupDirty = true;
    state.setupDraftRevision = (state.setupDraftRevision || 0) + 1;
    state.storageViews = normalizeStorageViews(ordered);
    state.selectedStorageViewId = selected.id;
    renderStorageViews();
  }

  function platformSetupCopy(platform) {
    // The admin service sends a summary for every platform, so there is no client-side fallback.
    return String(platformRequirements(platform)?.summary || "");
  }

  function renderSetupRequirementList(title, items, className) {
    const rows = Array.isArray(items) ? items.filter(Boolean) : [];
    if (!rows.length) {
      return "";
    }
    return `
      <section class="setup-requirement-group ${className}">
        <h4>${escapeHtml(title)}</h4>
        <ul>
          ${rows.map((item) => `<li>${escapeHtml(item)}</li>`).join("")}
        </ul>
      </section>
    `;
  }

  function renderSetupPlatformRequirements() {
    if (!elements.setupPlatformRequirements) {
      return;
    }
    const requirements = platformRequirements();
    if (!requirements) {
      elements.setupPlatformRequirements.innerHTML = "";
      return;
    }
    const groups = [
      renderSetupRequirementList("You will need", requirements.required, "is-required"),
      renderSetupRequirementList("Optional", requirements.optional, "is-optional"),
    ].filter(Boolean);
    const guidance = String(requirements.guidance || "").trim();
    elements.setupPlatformRequirements.innerHTML = `
      <div class="setup-requirements-grid">
        ${groups.join("")}
      </div>
      ${guidance ? `<p class="subtle action-note setup-requirements-guidance">${escapeHtml(guidance)}</p>` : ""}
    `;
  }

  function recommendedSshUserForPlatform(platform = currentSetupPlatform()) {
    return String(platform || "").toLowerCase() === "esxi" ? "root" : "jbodmap";
  }

  function defaultCommands(platform) {
    const key = String(platform || "core").toLowerCase();
    const commands = state.platformDefaults?.[key]?.ssh_commands;
    return Array.isArray(commands) ? commands : [];
  }

  function normalizeCommandText(text) {
    return String(text || "")
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean)
      .join("\n");
  }

  function loadSshCommandState(field, system) {
    if (!field) {
      return;
    }
    const redacted = system?.ssh_commands_redacted === true;
    const previews = redacted && Array.isArray(system?.ssh_commands)
      ? system.ssh_commands.map((value) => String(value || "")).filter(Boolean)
      : [];
    field.value = previews.join("\n");
    field.dataset.sshCommandsLoaded = system ? "true" : "false";
    field.dataset.sshCommandsRedacted = redacted ? "true" : "false";
    field.dataset.sshCommandsPreview = normalizeCommandText(field.value);
    field.dataset.sshCommandsSourceSystemId = redacted ? String(system?.id || "") : "";
  }

  function unchangedRedactedSshCommands(field) {
    return Boolean(
      field?.dataset?.sshCommandsRedacted === "true"
      && field?.dataset?.sshCommandsSourceSystemId
      && normalizeCommandText(field?.value) === String(field?.dataset?.sshCommandsPreview || "")
    );
  }

  function collectSshCommandUpdate(field, preserveRedactedSecrets = false) {
    const normalized = normalizeCommandText(field?.value);
    const commands = normalized ? normalized.split("\n") : [];
    const sourceSystemId = String(field?.dataset?.sshCommandsSourceSystemId || "");
    const preserve = Boolean(
      preserveRedactedSecrets
      && unchangedRedactedSshCommands(field)
    );
    return {
      ssh_commands: preserve ? [] : commands,
      ssh_commands_action: preserve
        ? "preserve"
        : field?.dataset?.sshCommandsLoaded === "true"
          ? "replace"
          : "default",
      ssh_commands_source_system_id: preserve ? sourceSystemId : null,
    };
  }

  function commandsTextForPlatform(platform) {
    return defaultCommands(platform).join("\n");
  }

  function setRecommendedCommands(platform) {
    if (!elements.setupSshCommands) {
      return;
    }
    elements.setupSshCommands.value = commandsTextForPlatform(platform);
    state.sshCommandsAutoPlatform = String(platform || "core").toLowerCase();
    scheduleSudoersPreviewRefresh(0);
  }

  function setRecommendedSshUser(platform) {
    if (!elements.setupSshUser) {
      return;
    }
    elements.setupSshUser.value = recommendedSshUserForPlatform(platform);
    state.sshUserAutoPlatform = String(platform || "core").toLowerCase();
    state.sshUserEdited = false;
  }

  function syncPlatformHelp() {
    if (!elements.setupPlatformHelp || !elements.setupPlatform) {
      return;
    }
    elements.setupPlatformHelp.textContent = platformSetupCopy(elements.setupPlatform.value);
    renderSetupPlatformRequirements();
  }

  function syncPlatformSpecificSetupFields() {
    const platform = currentSetupPlatform();
    const bootstrapSupported = platformSupportsBootstrap(platform);
    const savedSudoSupported = platformSupportsSavedSudo(platform);
    const ipmiOnly = platform === "ipmi";
    if (elements.setupSshSudoPasswordField) {
      elements.setupSshSudoPasswordField.classList.toggle("hidden", !savedSudoSupported);
    }
    if (!savedSudoSupported && elements.setupSshSudoPassword) {
      elements.setupSshSudoPassword.value = "";
    }
    if (elements.setupBootstrapPanel) {
      elements.setupBootstrapPanel.classList.toggle("is-disabled", !bootstrapSupported);
    }
    if (elements.setupBootstrapCopy) {
      elements.setupBootstrapCopy.textContent = bootstrapSupported
        ? platform === "core"
          ? "Log in once as root to install the app's key and give its user the TrueNAS permissions shown below. If the user doesn't exist yet, fill in Home directory with a folder on a pool under /mnt and setup creates it through TrueNAS. Root's password is not saved."
          : platform === "scale"
            ? "Create a local service account in TrueNAS SCALE first, with a home under /mnt or /home. Log in once as root to install its key and apply the permissions shown below. Root's password is not saved."
            : "Log in once as root to create a limited user for this app, install its key and allow only the commands it needs. Root's password is not saved."
        : ipmiOnly
          ? "Not needed for a management-controller-only system. Add SSH later if you want SMART details or bay positions."
          : "Not available on VMware ESXi. The app logs in with the SSH user and password or key above.";
    }
    if (elements.setupSshCommandsNote) {
      elements.setupSshCommandsNote.innerHTML = unchangedRedactedSshCommands(elements.setupSshCommands)
        ? "The saved commands are hidden. Leave these placeholder lines as they are to keep them, replace them with a new list, or clear every line to remove them."
        : bootstrapSupported
        ? platform === "core"
          ? "One per line. Lines starting with <code>sudo</code> become the permissions given to the user created above."
          : "One per line. See the preview above for the allowed <code>sudo</code> commands for the service account."
        : ipmiOnly
          ? "Optional. A management-controller-only system does not need SSH commands."
          : "One per line. These run read-only on the ESXi host.";
    }
  }

  function syncBmcFields() {
    const platform = currentSetupPlatform();
    const ipmiOnly = platform === "ipmi";
    const enabled = ipmiOnly || Boolean(elements.setupBmcEnabled?.checked);
    if (elements.setupBmcEnabled) {
      elements.setupBmcEnabled.checked = enabled;
      elements.setupBmcEnabled.disabled = ipmiOnly;
    }
    document.querySelectorAll("[data-bmc-field]").forEach((field) => {
      field.disabled = !enabled;
    });
    elements.bmcBays?.sync(ipmiOnly, enabled);
    if (elements.setupSshHostBmcWarning) {
      syncSshHostBmcWarning();
    }
  }

  function maybeLoadRecommendedCommands(force = false) {
    if (!elements.setupSshCommands || !elements.setupPlatform) {
      return;
    }
    const platform = elements.setupPlatform.value || "core";
    const currentValue = normalizeCommandText(elements.setupSshCommands.value);
    if (!force && currentValue) {
      const previousPlatform = state.sshCommandsAutoPlatform;
      if (!previousPlatform || previousPlatform === String(platform).toLowerCase()) {
        return;
      }
      const previousRecommended = normalizeCommandText(commandsTextForPlatform(previousPlatform));
      if (currentValue !== previousRecommended) {
        return;
      }
    }
    setRecommendedCommands(platform);
  }

  function maybeLoadRecommendedSshUser(force = false) {
    if (!elements.setupSshUser || !elements.setupPlatform) {
      return;
    }
    const platform = elements.setupPlatform.value || "core";
    const currentValue = String(elements.setupSshUser.value || "").trim();
    if (!force && state.sshUserEdited) {
      return;
    }
    if (!force && currentValue) {
      const previousPlatform = state.sshUserAutoPlatform;
      if (!previousPlatform || previousPlatform === String(platform).toLowerCase()) {
        return;
      }
      const previousRecommended = recommendedSshUserForPlatform(previousPlatform);
      if (currentValue !== previousRecommended) {
        return;
      }
    }
    setRecommendedSshUser(platform);
  }

  function collectSetupCommands() {
    return String(elements.setupSshCommands?.value || "")
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean);
  }

  function collectBootstrapSudoCommands() {
    return collectSetupCommands().filter((line) => /^sudo\b/i.test(line));
  }

  function collectBootstrapSudoCommandPayload() {
    // Saved commands are shown as hidden placeholders that never match /^sudo/, so
    // while they are unchanged the server resolves the saved sudo lines from the
    // source system instead of falling back to the platform defaults.
    const field = elements.setupSshCommands;
    const useSavedCommands = unchangedRedactedSshCommands(field);
    return {
      sudo_commands: collectBootstrapSudoCommands(),
      ssh_commands_source_system_id: useSavedCommands
        ? String(field?.dataset?.sshCommandsSourceSystemId || "")
        : null,
    };
  }

  function collectSudoersPreviewPayload() {
    const bootstrapEnabled = bootstrapEnabledForSession();
    return {
      platform: elements.setupPlatform?.value || "core",
      service_user: elements.setupSshUser?.value?.trim() || recommendedSshUserForPlatform(elements.setupPlatform?.value || "core"),
      install_sudo_rules: bootstrapEnabled && Boolean(elements.setupBootstrapInstallSudo?.checked),
      allow_write_commands: bootstrapEnabled
        && Boolean(elements.setupBootstrapInstallSudo?.checked)
        && Boolean(elements.setupBootstrapAllowWrites?.checked),
      ...(bootstrapEnabled
        ? collectBootstrapSudoCommandPayload()
        : { sudo_commands: [], ssh_commands_source_system_id: null }),
    };
  }

  function renderSudoersPreview(preview = {}) {
    if (
      !elements.setupBootstrapSudoersName
      || !elements.setupBootstrapSudoersDetail
      || !elements.setupBootstrapSudoersPreview
    ) {
      return;
    }
    const payload = collectSudoersPreviewPayload();
    const serviceUser = String(preview.service_user || payload.service_user || "jbodmap").trim() || "jbodmap";
    const filename = String(preview.filename || `truenas-jbod-ui-${serviceUser}`).trim();
    const detail = String(preview.detail || "").trim();
    const content = String(preview.content || "").trimEnd();
    const droppedCommandNames = Array.isArray(preview.dropped_command_names)
      ? preview.dropped_command_names
        .map((name) => String(name || "").trim())
        .filter((name, index, names) => /^[A-Za-z0-9._+-]{1,64}$/.test(name) && names.indexOf(name) === index)
      : [];
    const baseDetail = detail
      || "This preview shows the command-limited permissions requested for the service account.";
    const droppedDetail = droppedCommandNames.length
      ? ` Unrecognized custom sudo commands were omitted: ${droppedCommandNames.join(", ")}.`
      : "";

    elements.setupBootstrapSudoersName.textContent = filename;
    elements.setupBootstrapSudoersDetail.textContent = `${baseDetail}${droppedDetail}`;
    elements.setupBootstrapSudoersPreview.textContent =
      content || "# No sudoers preview available.\n";
  }

  function scheduleSudoersPreviewRefresh(delay = 180) {
    if (!elements.setupBootstrapSudoersPreview) {
      return;
    }
    if (state.sudoersPreviewTimerId) {
      window.clearTimeout(state.sudoersPreviewTimerId);
    }
    // The form changed: retire any preview still in flight now, so its answer
    // cannot render for the edited form before the debounced refresh runs.
    state.sudoersPreviewRequestSeq = (state.sudoersPreviewRequestSeq || 0) + 1;
    state.sudoersPreviewTimerId = window.setTimeout(() => {
      state.sudoersPreviewTimerId = null;
      void refreshSudoersPreview();
    }, Math.max(0, delay));
  }

  async function refreshSudoersPreview() {
    if (!elements.setupBootstrapSudoersPreview) {
      return;
    }
    // Take ownership before any early return: the local guidance below (ESXi,
    // BMC-only, bootstrap disabled) must retire every earlier request so its
    // late success or error cannot replace that guidance.
    const requestSeq = (state.sudoersPreviewRequestSeq || 0) + 1;
    state.sudoersPreviewRequestSeq = requestSeq;
    const payload = collectSudoersPreviewPayload();
    const bmcOnly = setupPlatformUsesBmcOnlyHost(payload.platform);
    if (elements.setupBootstrapSudoersPanel) {
      elements.setupBootstrapSudoersPanel.classList.toggle("hidden", bmcOnly);
    }
    if (!platformSupportsBootstrap(payload.platform)) {
      renderSudoersPreview(
        bmcOnly
          ? {
            service_user: payload.service_user,
            enabled: false,
            detail: BMC_ONLY_BOOTSTRAP_NOTE,
            content: `# ${BMC_ONLY_BOOTSTRAP_NOTE}\n`,
          }
          : {
            service_user: payload.service_user,
            enabled: false,
            detail: "VMware ESXi does not use the Linux sudoers/bootstrap path. Save the SSH host, root or key-based auth, and read-only runtime commands directly instead.",
            content: "# VMware ESXi does not use the Linux sudoers/bootstrap flow.\n# Keep the saved SSH credentials or key directly on the system entry instead.\n",
          }
      );
      return;
    }
    if (!bootstrapEnabledForSession()) {
      const middleware = payload.platform === "core" || payload.platform === "scale";
      renderSudoersPreview({
        service_user: payload.service_user,
        filename: middleware ? "midclt user.update USER_ID" : undefined,
        detail: middleware
          ? `Enable One-Time Bootstrap when you want to preview the exact ${payload.platform.toUpperCase()} midclt permission command for a bootstrap run.`
          : "Enable One-Time Bootstrap to preview sudo rules. Check setup reports whether this host needs exact per-device rules.",
        content: middleware
          ? `# One-Time Bootstrap is disabled for this edit session.\n# Enable it to preview the ${payload.platform.toUpperCase()} midclt permission command.\n`
          : "# One-Time Bootstrap is disabled for this edit session.\n# Enable it to preview the command-limited sudoers file.\n",
      });
      return;
    }
    try {
      const result = await fetchJson("/api/admin/system-setup/sudoers-preview", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (requestSeq !== state.sudoersPreviewRequestSeq) {
        return;
      }
      renderSudoersPreview({
        ...result,
        service_user: payload.service_user,
      });
    } catch (error) {
      if (requestSeq !== state.sudoersPreviewRequestSeq) {
        return;
      }
      renderSudoersPreview({
        service_user: payload.service_user,
        detail: `Unable to build the sudoers preview right now: ${error.message || error}`,
        content: `# Unable to build the sudoers preview\n# ${error.message || error}\n`,
      });
    }
  }

  function normalizeConnectionHost(value) {
    const rawValue = String(value || "").trim();
    if (!rawValue) {
      return "";
    }
    let normalized = rawValue.replace(/^[a-z][a-z0-9+.-]*:\/\//i, "");
    normalized = normalized.split(/[/?#]/)[0];
    if (normalized.startsWith("[") && normalized.includes("]")) {
      return normalized.slice(1, normalized.indexOf("]"));
    }
    const colonCount = (normalized.match(/:/g) || []).length;
    if (colonCount === 1) {
      return normalized.split(":")[0];
    }
    return normalized;
  }

  function comparableConnectionHost(value) {
    return normalizeConnectionHost(value).replace(/\.+$/, "").toLowerCase();
  }

  function sameConnectionHost(left, right) {
    const normalizedLeft = comparableConnectionHost(left);
    return Boolean(normalizedLeft && normalizedLeft === comparableConnectionHost(right));
  }

  function suggestedConnectionHost() {
    const explicitSshHost = normalizeConnectionHost(elements.setupSshHost?.value);
    if (explicitSshHost) {
      return explicitSshHost;
    }
    if (setupPlatformUsesBmcOnlyHost()) {
      return "";
    }
    const primaryHost = normalizeConnectionHost(elements.setupTruenasHost?.value);
    if (sameConnectionHost(primaryHost, elements.setupBmcHost?.value)) {
      return "";
    }
    return primaryHost;
  }

  const autoBootstrapHosts = new WeakMap();

  function syncBootstrapHost(suggestedHost = suggestedConnectionHost()) {
    const field = elements.setupBootstrapHost;
    if (!field) {
      return;
    }
    const current = field.value.trim();
    const autoValue = autoBootstrapHosts.get(field) || "";
    if (!current || current.toLowerCase() === autoValue.toLowerCase()) {
      field.value = suggestedHost;
      if (suggestedHost) {
        autoBootstrapHosts.set(field, suggestedHost);
      } else {
        autoBootstrapHosts.delete(field);
      }
    }
  }

  function syncSshHostBmcWarning() {
    const warning = elements.setupSshHostBmcWarning;
    if (!warning) {
      return;
    }
    const matchesBmc = Boolean(elements.setupSshEnabled?.checked)
      && sameConnectionHost(elements.setupSshHost?.value, elements.setupBmcHost?.value);
    warning.textContent = matchesBmc ? "This is also the BMC's address." : "";
    warning.classList.toggle("hidden", !matchesBmc);
  }

  function collectTlsServerName() {
    return elements.setupTlsServerName?.value?.trim() || "";
  }

  function suggestedTlsServerNames() {
    const names = new Set();
    const leaf = state.tlsInspection?.leaf || {};
    (Array.isArray(leaf.san_dns) ? leaf.san_dns : []).forEach((value) => {
      const cleaned = String(value || "").trim();
      if (cleaned) {
        names.add(cleaned);
      }
    });
    const subject = String(leaf.subject || "");
    const match = subject.match(/(?:^|,)CN=([^,]+)/i);
    if (match?.[1]) {
      names.add(match[1].trim());
    }
    return Array.from(names);
  }

  function normalizeKeyMode(value) {
    return value === "generate" || value === "manual" || value === "none" ? value : "reuse";
  }

  function defaultKeyMode() {
    return state.sshKeys.length ? "reuse" : "generate";
  }

  function normalizeKeyName(value) {
    return String(value || "")
      .trim()
      .replace(/[^a-zA-Z0-9._-]+/g, "-")
      .replace(/^[._-]+|[._-]+$/g, "")
      .toLowerCase()
      .slice(0, 128);
  }

  function suggestedKeyName() {
    const idCandidate = normalizeKeyName(elements.setupSystemId?.value);
    const labelCandidate = normalizeKeyName(elements.setupSystemLabel?.value);
    const hostCandidate = normalizeKeyName(
      String(elements.setupTruenasHost?.value || "")
        .replace(/^https?:\/\//i, "")
        .split("/")[0]
        .split(":")[0]
    );
    if (idCandidate) {
      return `id_${idCandidate}`;
    }
    if (labelCandidate) {
      return `id_${labelCandidate}`;
    }
    if (hostCandidate) {
      return `id_${hostCandidate}`;
    }
    return "id_truenas";
  }

  // The name offered for a new key follows this form until someone types one.
  function offerKeyName() {
    const field = elements.setupGenerateKeyName;
    if (field && elements.setupSshKeyMode?.value === "generate"
      && (!normalizeKeyName(field.value) || field.value === state.offeredKeyName)) {
      field.value = state.offeredKeyName = suggestedKeyName();
    }
  }

  function sshKeyOption(key) {
    return key.source === "external" ? `external:${key.name}` : key.name;
  }

  function getSshKeyByName(name) {
    return state.sshKeys.find((key) => sshKeyOption(key) === name) || null;
  }

  function loadSetupSshKey(system) {
    const id = system?.ssh_key_id;
    const path = id || system?.ssh_key_path_explicit === false ? "" : system?.ssh_key_path || "";
    const matching = id ? state.sshKeys.find((key) => key.source === "external" && key.name === id) : state.sshKeys.find((key) =>
      system?.ssh_key_path && (path || key.source !== "external")
      && [key.runtime_private_path, key.private_path].includes(system.ssh_key_path));
    state.missingSshKeyId = id && !matching ? id : "";
    if (elements.setupSshExistingKey) elements.setupSshExistingKey.value = "";
    if (elements.setupSshKeyPath) elements.setupSshKeyPath.value = path;
    if (elements.setupGenerateKeyName) elements.setupGenerateKeyName.value = "";
    if (!elements.setupSshKeyMode) return;
    if (!system) {
      elements.setupSshKeyMode.value = defaultKeyMode();
      if (state.sshKeys.length && !state.sshKeys.some((key) => key.source === "external")) {
        renderSshKeyOptions(state.sshKeys[0].name);
        applySelectedKey();
      }
    } else if (matching) {
      elements.setupSshKeyMode.value = "reuse";
      renderSshKeyOptions(sshKeyOption(matching));
    } else {
      elements.setupSshKeyMode.value = path ? "manual" : (!id && system.ssh_password_configured ? "none" : "reuse");
    }
  }

  function renderSshKeyOptions(preferredName = "") {
    if (!elements.setupSshExistingKey) {
      return;
    }
    if (!state.sshKeys.length) {
      elements.setupSshExistingKey.innerHTML = state.loadedSystemId
        ? '<option value="">No key selected</option>' : '<option value="">No SSH keys found</option>';
      elements.setupSshExistingKey.value = "";
      return;
    }
    const options = state.sshKeys.map((key) => {
      const source = key.source === "external" ? " · Provided by the platform" : "";
      const label = `${key.name} (${key.algorithm || "ssh"})${source}`;
      return `<option value="${escapeHtml(sshKeyOption(key))}">${escapeHtml(label)}</option>`;
    });
    // Preserve an explicit blank selection across re-renders and refreshes.
    const select = elements.setupSshExistingKey;
    const firstList = !select.innerHTML || select.options?.length === 1;
    const managedOnly = !state.sshKeys.some((key) => key.source === "external");
    const fallback = managedOnly && firstList && !preferredName && !state.loadedSystemId && !state.missingSshKeyId
      ? state.sshKeys[0].name : "";
    select.innerHTML = '<option value="">No key selected</option>' + options.join("");
    select.value = getSshKeyByName(preferredName) ? preferredName : fallback;
  }

  function applySelectedKey() {
    if (!elements.setupSshKeyPath || normalizeKeyMode(elements.setupSshKeyMode?.value) !== "reuse") {
      return;
    }
    const selectedKey = getSshKeyByName(elements.setupSshExistingKey?.value);
    if (!selectedKey) {
      elements.setupSshKeyPath.value = "";
      return;
    }
    elements.setupSshKeyPath.value = selectedKey.runtime_private_path || selectedKey.private_path || elements.setupSshKeyPath.value;
  }

  function syncKeyHelp() {
    const badge = elements.setupPlatformKeyBadge;
    badge?.classList.add("hidden");
    if (elements.setupSshKeyWarnings) {
      elements.setupSshKeyWarnings.textContent = (state.sshKeyWarnings || []).join(" ");
    }
    if (!elements.setupSshKeyHelp) {
      return;
    }
    if (!elements.setupSshEnabled?.checked) {
      if (elements.setupBootstrapKeyProblem) {
        elements.setupBootstrapKeyProblem.textContent = "";
        elements.setupBootstrapKeyProblem.hidden = true;
      }
      elements.setupSshKeyHelp.textContent = "Turn on SSH to choose a key.";
      return;
    }
    if (state.sshKeysLoading) {
      elements.setupSshKeyHelp.textContent = "Loading keys...";
      return;
    }
    const mode = normalizeKeyMode(elements.setupSshKeyMode?.value);
    const selectedKey = mode === "reuse" && getSshKeyByName(elements.setupSshExistingKey?.value);
    if (selectedKey || (state.missingSshKeyId && getSshKeyByName(`external:${state.missingSshKeyId}`))) {
      state.missingSshKeyId = "";
    }
    const missing = state.missingSshKeyId ? ` Platform key '${state.missingSshKeyId}' is unavailable.` : "";
    const problem = mode === "generate" ? "Create the SSH key pair before setting up the user."
      : mode === "none" ? "Saving “Password only” clears this system's SSH key selection without deleting the key."
        : selectedKey || (mode === "manual" && elements.setupSshKeyPath?.value.trim()) ? ""
          : `No key selected.${missing} Choose the system's key under SSH Key Source.`;
    if (elements.setupBootstrapKeyProblem) {
      elements.setupBootstrapKeyProblem.textContent = problem;
      // Only generation needs a separate explanation below the picker.
      elements.setupBootstrapKeyProblem.hidden = !problem || mode !== "generate";
      if (problem) elements.setupBootstrapButton.disabled = true;
    }
    if (mode === "reuse") {
      if (!selectedKey) {
        elements.setupSshKeyHelp.textContent = problem;
        return;
      }
      if (selectedKey.source === "external") badge?.classList.remove("hidden");
      const label = selectedKey.source === "external" ? selectedKey.name : selectedKey.runtime_private_path || selectedKey.private_path;
      elements.setupSshKeyHelp.textContent = `Using ${label} (${selectedKey.fingerprint}).`;
      return;
    }
    if (mode === "generate") {
      const generatedName = normalizeKeyName(elements.setupGenerateKeyName?.value) || suggestedKeyName();
      elements.setupSshKeyHelp.textContent = `A new key will be created as ${generatedName}.`;
      return;
    }
    if (mode === "none") {
      elements.setupSshKeyHelp.textContent = problem;
      return;
    }
    const path = elements.setupSshKeyPath?.value.trim();
    elements.setupSshKeyHelp.textContent = path ? `Key path: ${path}.` : problem;
  }

  function syncKeyMode() {
    const mode = normalizeKeyMode(elements.setupSshKeyMode?.value);
    const selected = elements.setupSshExistingKey?.value || "";
    if (mode === "reuse" && selected.startsWith("external:") && !getSshKeyByName(selected)) {
      state.missingSshKeyId = selected.slice("external:".length);
    }
    if (elements.setupSshKeyMode) {
      elements.setupSshKeyMode.value = mode;
    }
    if (elements.setupReuseKeyPanel) {
      elements.setupReuseKeyPanel.classList.toggle("hidden", mode !== "reuse");
    }
    if (elements.setupGenerateKeyPanel) {
      elements.setupGenerateKeyPanel.classList.toggle("hidden", mode !== "generate");
    }
    if (elements.setupManualKeyPanel) {
      elements.setupManualKeyPanel.classList.toggle("hidden", mode !== "manual");
    }
    if (elements.setupSshKeyPath) {
      elements.setupSshKeyPath.readOnly = mode !== "manual";
      // The list filled the box in; a typed path stays for "Type a path".
      const listedKey = mode === "generate" && state.shownSshKeyMode === "reuse"
        && elements.setupSshKeyPath.value !== (isEditingLoadedSystem() && getSystemById(state.loadedSystemId)?.ssh_key_path);
      if (mode === "none" || listedKey) {
        elements.setupSshKeyPath.value = "";
      }
    }
    state.shownSshKeyMode = mode;
    offerKeyName();
    renderSshKeyOptions(selected);
    if (mode === "reuse") {
      applySelectedKey();
    }
    syncKeyHelp();
  }

  let sshFieldNodes = null;
  let sshBodyNodes = null;

  function syncSshFields() {
    const enabled = Boolean(elements.setupSshEnabled?.checked);
    if (!sshFieldNodes) {
      // The SSH fields are static template markup; this runs on every platform change
      // and SSH toggle, so look them up once instead of walking the document each time.
      sshFieldNodes = Array.from(document.querySelectorAll("[data-ssh-field]"));
    }
    sshFieldNodes.forEach((field) => {
      field.disabled = !enabled;
    });
    if (!sshBodyNodes) {
      sshBodyNodes = Array.from(document.querySelectorAll(".setup-ssh-body"));
    }
    // With SSH off the fields are unusable, so hide them rather than make a
    // first-time user scroll past a block of disabled inputs to reach Save.
    sshBodyNodes.forEach((node) => {
      node.classList.toggle("hidden", !enabled);
    });
    if (elements.setupRefreshKeysButton) {
      elements.setupRefreshKeysButton.disabled = !enabled;
    }
    if (elements.setupGenerateKeyButton) {
      elements.setupGenerateKeyButton.disabled = !enabled;
    }
    if (elements.setupLoadRecommendedButton) {
      elements.setupLoadRecommendedButton.disabled = !enabled;
    }
    if (enabled && elements.setupSshHost && !elements.setupSshHost.value.trim()) {
      elements.setupSshHost.value = suggestedConnectionHost();
    }
    if (enabled) {
      maybeLoadRecommendedSshUser();
    }
    if (enabled && elements.setupBootstrapHost) {
      syncBootstrapHost();
    }
    if (elements.setupSshHostBmcWarning) {
      syncSshHostBmcWarning();
    }
    syncPlatformSpecificSetupFields();
    syncBootstrapFields();
    syncEsxiHostPrepFields();
    syncKeyMode();
  }

  function bootstrapEnabledForSession() {
    return Boolean(
      elements.setupSshEnabled?.checked
      && platformSupportsBootstrap()
      && elements.setupBootstrapEnabled?.checked
    );
  }

  function syncBootstrapFields() {
    const sshEnabled = Boolean(elements.setupSshEnabled?.checked);
    const bootstrapSupported = platformSupportsBootstrap();
    if (!bootstrapSupported && elements.setupBootstrapEnabled) {
      elements.setupBootstrapEnabled.checked = false;
    }
    if (!bootstrapSupported && elements.setupBootstrapInstallSudo) {
      elements.setupBootstrapInstallSudo.checked = false;
    }
    if (!bootstrapSupported && elements.setupBootstrapAllowWrites) {
      elements.setupBootstrapAllowWrites.checked = false;
    }
    const bootstrapEnabled = bootstrapEnabledForSession();
    if (elements.setupBootstrapEnabled) {
      elements.setupBootstrapEnabled.disabled = !sshEnabled || !bootstrapSupported;
    }
    if (elements.setupBootstrapServiceHomeField) {
      // TrueNAS CORE only: home for a service account bootstrap has to create (#947).
      elements.setupBootstrapServiceHomeField.classList.toggle("hidden", currentSetupPlatform() !== "core");
    }
    document.querySelectorAll("[data-bootstrap-field]").forEach((field) => {
      field.disabled = !bootstrapEnabled;
    });
    if (elements.setupBootstrapKeyProblem?.textContent) elements.setupBootstrapButton.disabled = true;
    const installReadCommands = bootstrapEnabled && Boolean(elements.setupBootstrapInstallSudo?.checked);
    if (elements.setupBootstrapAllowWrites) {
      if (!installReadCommands) {
        elements.setupBootstrapAllowWrites.checked = false;
      }
      elements.setupBootstrapAllowWrites.disabled = !installReadCommands;
    }
    if (elements.setupBootstrapCleanup) {
      const supported = ["linux", "quantastor"].includes(currentSetupPlatform());
      elements.setupBootstrapCleanupField.classList.toggle("hidden", !supported);
      elements.setupBootstrapCleanup.disabled = !supported || !installReadCommands;
      if (elements.setupBootstrapCleanup.disabled) elements.setupBootstrapCleanup.checked = false;
    }
    const allowWriteCommands = installReadCommands && Boolean(elements.setupBootstrapAllowWrites?.checked);
    if (elements.setupBootstrapWriteNote) {
      elements.setupBootstrapWriteNote.textContent = allowWriteCommands
        ? "The appliance will allow the app's command-limited identify-light and disk-inventory actions."
        : "Without this permission, identify-light and other write actions will be refused by the appliance. Read-only commands are granted by default.";
    }
    if (elements.setupBootstrapFields) {
      elements.setupBootstrapFields.classList.toggle("is-disabled", sshEnabled && !bootstrapEnabled);
    }
    if (elements.setupBootstrapResult) {
      if (currentSetupPlatform() === "ipmi") {
        elements.setupBootstrapResult.textContent = "This system is managed through its BMC. No host login is needed.";
      } else if (!sshEnabled) {
        elements.setupBootstrapResult.textContent = "Enable SSH enrichment first if you want to use one-time bootstrap.";
      } else if (!bootstrapSupported) {
        elements.setupBootstrapResult.textContent = setupPlatformUsesBmcOnlyHost()
          ? BMC_ONLY_BOOTSTRAP_NOTE
          : "VMware ESXi does not use the one-time Linux service-account bootstrap. Save the SSH host, root or key-based auth, and read-only runtime commands directly instead.";
      } else if (!bootstrapEnabled) {
        elements.setupBootstrapResult.textContent = "Bootstrap is off by default for saved systems. Enable it only when you intend to run one-time service-account setup.";
      } else if (!installReadCommands) {
        elements.setupBootstrapResult.textContent = "The account key will be installed without command permissions. Actions that need sudo will be refused by the appliance.";
      } else if (allowWriteCommands) {
        elements.setupBootstrapResult.textContent = "Read commands will be granted, and the appliance will allow command-limited identify-light and TrueNAS disk-inventory actions.";
      } else {
        elements.setupBootstrapResult.textContent = "Read commands will be granted. Without the write opt-in, identify-light and other write actions will be refused by the appliance.";
      }
    }
  }

  function currentStagedEsxiHostPrepPackages() {
    return Array.isArray(state.esxiHostPrep?.staged_packages) ? state.esxiHostPrep.staged_packages : [];
  }

  function getSelectedEsxiHostPrepPackage() {
    const token = elements.setupEsxiHostPrepPackageSelect?.value || state.selectedEsxiHostPrepToken || "";
    return currentStagedEsxiHostPrepPackages().find((item) => item.token === token) || null;
  }

  function formatRelativeAge(value, now = Date.now()) {
    const date = new Date(value || "");
    if (!value || Number.isNaN(date.getTime())) {
      return "";
    }
    const elapsedMinutes = Math.max(0, Math.round((now - date.getTime()) / 60000));
    if (elapsedMinutes < 1) {
      return "just now";
    }
    if (elapsedMinutes < 60) {
      return `${elapsedMinutes} minute${elapsedMinutes === 1 ? "" : "s"} ago`;
    }
    const elapsedHours = Math.round(elapsedMinutes / 60);
    if (elapsedHours < 48) {
      return `${elapsedHours} hour${elapsedHours === 1 ? "" : "s"} ago`;
    }
    const elapsedDays = Math.round(elapsedHours / 24);
    return `${elapsedDays} day${elapsedDays === 1 ? "" : "s"} ago`;
  }

  function describeStagedPackage(item) {
    if (!item) {
      return "";
    }
    const age = formatRelativeAge(item.created_at);
    return [
      item.filename || item.token || "package",
      formatBytes(item.size_bytes),
      age ? `uploaded ${age}` : "",
    ].filter(Boolean).join(", ");
  }

  function describeEsxiHostPrepInstall(result) {
    const verification = result?.verification?.summary?.detail || "";
    return [
      result?.remote_path ? `Copied to ${result.remote_path}.` : "",
      (result?.detail || "").includes(verification) ? "" : verification, // The main message can name it already.
      result?.cleanup_result?.ok === false ? `Remote cleanup failed (${result.cleanup_result.reason || "unknown"}; exit ${result.cleanup_result.exit_code ?? "unknown"}).` : "",
    ].filter(Boolean).join(" ");
  }

  // What the last upload or install did. The hint and file details above it follow the
  // file picker and never replace it; only the next action or another system does.
  function showEsxiHostPrepOutcome(text, tone = "", banner = text) {
    if (elements.setupEsxiHostPrepOutcome) {
      elements.setupEsxiHostPrepOutcome.textContent = text;
    }
    if (tone) {
      setBanner(banner, tone);
    }
  }

  function renderEsxiHostPrepPackages(preferredToken = state.selectedEsxiHostPrepToken || "") {
    const packages = currentStagedEsxiHostPrepPackages();
    if (elements.setupEsxiHostPrepTempDir) {
      elements.setupEsxiHostPrepTempDir.textContent = state.esxiHostPrep?.temp_dir || "/tmp";
    }
    if (!elements.setupEsxiHostPrepPackageSelect) {
      return;
    }
    if (!packages.length) {
      elements.setupEsxiHostPrepPackageSelect.innerHTML = '<option value="">No staged ESXi packages yet</option>';
      elements.setupEsxiHostPrepPackageSelect.value = "";
      state.selectedEsxiHostPrepToken = "";
      if (elements.setupEsxiHostPrepDetail) {
        elements.setupEsxiHostPrepDetail.textContent = "";
      }
      return;
    }
    const selectedToken = packages.some((item) => item.token === preferredToken)
      ? preferredToken
      : (packages[0]?.token || "");
    elements.setupEsxiHostPrepPackageSelect.innerHTML = packages
      .map((item) => {
        const parts = [
          item.filename || item.token,
          item.install_mode === "vib" ? "VIB" : "ZIP",
          formatBytes(item.size_bytes),
          formatLocalTimestamp(item.created_at),
        ].filter(Boolean);
        return `<option value="${escapeHtml(item.token || "")}">${escapeHtml(parts.join(" · "))}</option>`;
      })
      .join("");
    elements.setupEsxiHostPrepPackageSelect.value = selectedToken;
    state.selectedEsxiHostPrepToken = selectedToken;
    if (elements.setupEsxiHostPrepDetail) {
      const selectedPackage = packages.find((item) => item.token === selectedToken) || null;
      elements.setupEsxiHostPrepDetail.textContent = describeStagedPackage(selectedPackage);
    }
  }

  function syncEsxiHostPrepFields() {
    const esxiSupported = platformSupportsEsxiHostPrep();
    const sshEnabled = Boolean(elements.setupSshEnabled?.checked);
    const packages = currentStagedEsxiHostPrepPackages();
    if (elements.setupEsxiHostPrepPanel) {
      // StorCLI install runs over SSH, so keep it out of step 3 until SSH is on.
      elements.setupEsxiHostPrepPanel.classList.toggle("hidden", !esxiSupported || !sshEnabled);
    }
    if (!esxiSupported) {
      return;
    }
    renderEsxiHostPrepPackages(state.selectedEsxiHostPrepToken);
    if (elements.setupEsxiHostPrepCopy) {
      elements.setupEsxiHostPrepCopy.textContent = sshEnabled
        ? "Upload the StorCLI .zip or .vib from Broadcom, then install it on the host over SSH."
        : "Turn on SSH above first. The install uses the SSH login from this form.";
    }
    if (elements.setupEsxiHostPrepPickButton) {
      elements.setupEsxiHostPrepPickButton.disabled = !sshEnabled;
    }
    if (elements.setupEsxiHostPrepUploadButton) {
      elements.setupEsxiHostPrepUploadButton.disabled = !sshEnabled;
    }
    if (elements.setupEsxiHostPrepPackageSelect) {
      elements.setupEsxiHostPrepPackageSelect.disabled = !sshEnabled || !packages.length;
    }
    if (elements.setupEsxiHostPrepInstallButton) {
      elements.setupEsxiHostPrepInstallButton.disabled = !sshEnabled || !packages.length;
    }
    if (elements.setupEsxiHostPrepResult) {
      const ready = packages.length ? "Press Install on host when you are ready." : "Upload a .zip or .vib first.";
      elements.setupEsxiHostPrepResult.textContent = sshEnabled ? ready : "Turn on SSH first.";
    }
  }

  function toggleBundlePathSelection(bundleType, pathKey) {
    const group = bundlePathGroupByKey(pathKey);
    if (!group) {
      return;
    }
    if (bundleType === "debug" && Boolean(elements.debugScrubSecretsToggle?.checked) && group.sensitive) {
      setBanner("Debug bundles never include keys or trust files.", "info");
      return;
    }
    const selectedKeys = selectedBundlePathKeys(bundleType);
    if (selectedKeys.includes(pathKey)) {
      if (selectedKeys.length === 1) {
        setBanner("Keep at least one included path selected for this bundle.", "info");
        return;
      }
      setSelectedBundlePathKeys(bundleType, selectedKeys.filter((key) => key !== pathKey));
    } else {
      setSelectedBundlePathKeys(bundleType, [...selectedKeys, pathKey]);
    }
    renderBackupPaths();
    syncBackupControls();
  }

  function syncSingleBundleControls(bundleType, config) {
    const lockedSelection = bundleHasLockedSelection(bundleType);
    const manualEncrypt = Boolean(state[config.manualEncryptKey]);
    const encryptEnabled = lockedSelection || manualEncrypt;
    if (config.encryptToggle) {
      config.encryptToggle.checked = encryptEnabled;
      config.encryptToggle.disabled = lockedSelection;
    }
    if (config.packagingSelect) {
      const currentPackaging = config.packagingSelect.value || config.defaultPackaging || "tar.zst";
      if (encryptEnabled && config.streamEncryptedFull) {
        // #397: an encrypted FULL backup (with history) defaults to tar.zst in the
        // TJBENC02 envelope; 7z stays available for older app versions and 7-Zip.
        if (state[config.forced7zKey] || (currentPackaging !== "7z" && currentPackaging !== "tar.zst")) {
          if (!state[config.forced7zKey] && currentPackaging && currentPackaging !== "7z") {
            state[config.lastPlainPackagingKey] = currentPackaging;
          }
          config.packagingSelect.value = "tar.zst";
          state[config.forced7zKey] = true;
        }
        config.packagingSelect.disabled = false;
      } else if (encryptEnabled) {
        if (!state[config.forced7zKey] && currentPackaging && currentPackaging !== "7z") {
          state[config.lastPlainPackagingKey] = currentPackaging;
        }
        config.packagingSelect.value = "7z";
        config.packagingSelect.disabled = true;
        state[config.forced7zKey] = true;
      } else {
        config.packagingSelect.disabled = false;
        if (
          state[config.forced7zKey]
          && state[config.lastPlainPackagingKey]
          && state[config.lastPlainPackagingKey] !== "7z"
        ) {
          config.packagingSelect.value = state[config.lastPlainPackagingKey];
        }
        state[config.forced7zKey] = false;
      }
    }
    if (config.passphraseField) {
      config.passphraseField.disabled = !encryptEnabled;
      if (!encryptEnabled) {
        config.passphraseField.value = "";
      }
    }
  }

  function getDebugExportPolicy() {
    const encrypt = Boolean(elements.debugEncryptToggle?.checked);
    const scrubSecrets = Boolean(elements.debugScrubSecretsToggle?.checked);
    const passphrase = readOptionalSecretValue(elements.debugExportPassphrase);
    if (encrypt && !passphrase) {
      return {
        allowed: false,
        guidance: "Enter a passphrase before exporting an encrypted debug bundle.",
      };
    }
    if (
      !encrypt
      && !scrubSecrets
      && !Boolean(state.backupDefaults?.allow_plaintext_backup_export)
    ) {
      return {
        allowed: false,
        guidance: "Enable secret scrubbing or encryption before exporting this debug bundle.",
      };
    }
    return { allowed: true, guidance: null };
  }

  // Full backup export always sends scrub_secrets=false, so the server's export policy
  // (validate_admin_export_policy) can only accept it encrypted unless plaintext export is
  // explicitly allowed. Preflight the same rule here so the button says so before the click (#284).
  function getBackupExportPolicy() {
    const encrypt = Boolean(elements.backupEncryptToggle?.checked);
    const passphrase = readOptionalSecretValue(elements.backupExportPassphrase);
    if (encrypt && !passphrase) {
      return {
        allowed: false,
        guidance: "Enter a passphrase before exporting an encrypted backup.",
      };
    }
    if (!encrypt && !Boolean(state.backupDefaults?.allow_plaintext_backup_export)) {
      return {
        allowed: false,
        guidance: "Enable encryption before exporting a full backup. Plaintext backup export is disabled unless ADMIN_ALLOW_PLAINTEXT_BACKUP_EXPORT=true.",
      };
    }
    return { allowed: true, guidance: null };
  }

  function syncBackupControls() {
    let rerenderPaths = false;
    if (elements.debugScrubSecretsToggle?.checked) {
      const filteredKeys = state.selectedDebugPaths.filter((key) => !Boolean(bundlePathGroupByKey(key)?.sensitive));
      if (filteredKeys.length !== state.selectedDebugPaths.length) {
        state.selectedDebugPaths = filteredKeys;
        rerenderPaths = true;
      }
    }
    if (rerenderPaths) {
      renderBackupPaths();
    }
    syncSingleBundleControls("backup", {
      encryptToggle: elements.backupEncryptToggle,
      packagingSelect: elements.backupPackaging,
      passphraseField: elements.backupExportPassphrase,
      defaultPackaging: state.backupDefaults.packaging || "tar.zst",
      lastPlainPackagingKey: "backupLastPlainPackaging",
      forced7zKey: "backupForced7z",
      manualEncryptKey: "backupManualEncrypt",
      streamEncryptedFull: Array.isArray(state.selectedBackupPaths) && state.selectedBackupPaths.includes("history_db"),
    });
    syncSingleBundleControls("debug", {
      encryptToggle: elements.debugEncryptToggle,
      packagingSelect: elements.debugPackaging,
      passphraseField: elements.debugExportPassphrase,
      defaultPackaging: state.backupDefaults.debug_packaging || "tar.zst",
      lastPlainPackagingKey: "debugLastPlainPackaging",
      forced7zKey: "debugForced7z",
      manualEncryptKey: "debugManualEncrypt",
    });
    const debugPolicy = getDebugExportPolicy();
    const backupPolicy = getBackupExportPolicy();
    const withoutDocker = Boolean(state.restoreWithoutDocker);
    elements.backupImportPauseControls?.classList.toggle("hidden", withoutDocker);
    if (elements.backupImportNote) {
      const importNotice = withoutDocker ? UNPAUSED_RESTORE_NOTE : "";
      elements.backupImportNote.textContent = importNotice;
      elements.backupImportNote.hidden = !importNotice;
    }
    if (elements.backupLibraryRestoreNote) {
      const baseLibraryNote = "Have a backup file that isn't listed? Use Restore on the Setup + Maintenance page to upload it.";
      const note = withoutDocker ? `${UNPAUSED_RESTORE_NOTE} ${baseLibraryNote}` : baseLibraryNote;
      const modeChanged = state.lastBackupLibraryWithoutDocker !== withoutDocker;
      state.lastBackupLibraryWithoutDocker = withoutDocker;
      if (elements.backupLibraryRestoreNote.textContent !== note || modeChanged) {
        elements.backupLibraryRestoreNote.textContent = note;
        if (backupLibrary?.state.data) backupLibrary.render();
      }
    }
    if (elements.backupImportButton) {
      elements.backupImportButton.disabled = Boolean(state.operationPromises?.importBackup);
    }
    if (elements.backupExportButton) {
      elements.backupExportButton.disabled = Boolean(state.operationPromises?.exportBackup) || !state.selectedBackupPaths.length || !backupPolicy.allowed;
    }
    if (elements.backupExportResult) {
      if (!backupPolicy.allowed) {
        elements.backupExportResult.textContent = backupPolicy.guidance;
        state.backupExportPolicyGuidanceActive = true;
      } else if (state.backupExportPolicyGuidanceActive) {
        elements.backupExportResult.textContent = "You can export while the app is running.";
        state.backupExportPolicyGuidanceActive = false;
      }
    }
    if (elements.backupExportRestartToggle) {
      const stopEnabled = Boolean(elements.backupExportStopToggle?.checked);
      elements.backupExportRestartToggle.disabled = !stopEnabled;

    }
    if (elements.backupImportRestartToggle) {
      const stopEnabled = Boolean(elements.backupImportStopToggle?.checked);
      elements.backupImportRestartToggle.disabled = !stopEnabled;

    }
    if (elements.debugExportButton) {
      elements.debugExportButton.disabled = Boolean(state.operationPromises?.exportDebugBundle) || !state.selectedDebugPaths.length || !debugPolicy.allowed;
    }
    if (elements.debugExportResult) {
      if (!debugPolicy.allowed) {
        elements.debugExportResult.textContent = debugPolicy.guidance;
        state.debugExportPolicyGuidanceActive = true;
      } else if (state.debugExportPolicyGuidanceActive) {
        elements.debugExportResult.textContent = "Export a local support snapshot.";
        state.debugExportPolicyGuidanceActive = false;
      }
    }
    if (elements.debugExportRestartToggle) {
      const stopEnabled = Boolean(elements.debugExportStopToggle?.checked);
      elements.debugExportRestartToggle.disabled = !stopEnabled;

    }
  }

  function readSelectedImportFile() {
    return elements.backupImportFile?.files?.[0] || null;
  }

  function resetSetupForm() {
    retireAdminEditorControls();
    state.setupEditorGeneration = (state.setupEditorGeneration || 0) + 1;
    state.loadedSystemId = null;
    state.trustedLeafPath = null;
    state.selectedProfileId = "";
    clearTlsInspection();
    state.lastTlsValidation = null;
    state.haNodes = [];
    state.haNodesLoading = false;
    state.sshUserAutoPlatform = null;
    state.sshUserEdited = false;
    state.storageViews = [];
    state.autoStorageViews = true;
    state.viewOrder = [];
    resetStorageViewCandidateState();
    resetLiveEnclosureState();
    state.selectedStorageViewId = "";
    if (elements.setupSystemLabel) {
      elements.setupSystemLabel.value = "";
    }
    if (elements.setupSystemId) {
      elements.setupSystemId.value = "";
    }
    if (elements.setupPlatform) {
      elements.setupPlatform.value = "core";
    }
    if (elements.setupProfile) {
      elements.setupProfile.value = "";
    }
    if (elements.setupMakeDefault) {
      elements.setupMakeDefault.checked = false;
    }
    if (elements.setupTruenasHost) {
      elements.setupTruenasHost.value = "";
    }
    if (elements.setupVerifySsl) {
      elements.setupVerifySsl.checked = false;
    }
    if (elements.setupTlsCaBundlePath) {
      elements.setupTlsCaBundlePath.value = "";
    }
    if (elements.setupTlsServerName) {
      elements.setupTlsServerName.value = "";
    }
    if (elements.setupEnclosureFilter) {
      elements.setupEnclosureFilter.value = "";
    }
    if (elements.setupProxmoxToken) elements.setupProxmoxToken.value = "";
    if (elements.setupProxmoxPin) elements.setupProxmoxPin.value = "";
    redactSecretFields(null);
    if (elements.setupApiUser) {
      elements.setupApiUser.value = "";
    }
    if (elements.setupBmcEnabled) {
      elements.setupBmcEnabled.checked = false;
    }
    if (elements.setupBmcHost) {
      elements.setupBmcHost.value = "";
    }
    if (elements.setupBmcUsername) {
      elements.setupBmcUsername.value = "";
    }
    if (elements.setupBmcVerifySsl) {
      elements.setupBmcVerifySsl.checked = false;
    }
    if (elements.setupBmcTimeoutSeconds) {
      elements.setupBmcTimeoutSeconds.value = "15";
    }
    if (elements.setupSshEnabled) {
      elements.setupSshEnabled.checked = false;
    }
    if (elements.setupHaEnabled) {
      elements.setupHaEnabled.checked = false;
    }
    if (elements.setupSshHost) {
      elements.setupSshHost.value = "";
    }
    if (elements.setupSshUser) {
      elements.setupSshUser.value = "";
    }
    if (elements.setupSshPort) {
      elements.setupSshPort.value = "22";
    }
    loadSetupSshKey(null);
    if (elements.setupSshStrictHostKey) {
      elements.setupSshStrictHostKey.checked = true;
    }
    if (elements.setupSshCommands) {
      loadSshCommandState(elements.setupSshCommands, null);
      setRecommendedCommands("core");
    }
    if (elements.setupBootstrapHost) {
      elements.setupBootstrapHost.value = "";
      if (typeof autoBootstrapHosts !== "undefined") autoBootstrapHosts.delete(elements.setupBootstrapHost);
      if (elements.setupBootstrapCleanup) elements.setupBootstrapCleanup.checked = false;
    }
    if (elements.setupBootstrapEnabled) {
      elements.setupBootstrapEnabled.checked = false;
    }
    if (elements.setupBootstrapUser) {
      elements.setupBootstrapUser.value = "root";
    }
    if (elements.setupBootstrapPassword) {
      elements.setupBootstrapPassword.value = "";
    }
    if (elements.setupBootstrapKeyPath) {
      elements.setupBootstrapKeyPath.value = "";
    }
    if (elements.setupBootstrapServiceHome) {
      elements.setupBootstrapServiceHome.value = "";
    }
    if (elements.setupBootstrapInstallSudo) {
      elements.setupBootstrapInstallSudo.checked = true;
    }
    if (elements.setupBootstrapAllowWrites) {
      elements.setupBootstrapAllowWrites.checked = false;
    }
    if (elements.setupTlsCaFile) {
      elements.setupTlsCaFile.value = "";
    }
    if (elements.setupTlsCaFileLabel) {
      elements.setupTlsCaFileLabel.textContent = "No file selected";
    }
    if (elements.setupTlsImportResult) {
      elements.setupTlsImportResult.textContent = "Import your own CA certificate if your NAS uses one.";
    }
    if (elements.setupBootstrapResult) {
      elements.setupBootstrapResult.textContent = "Bootstrap is off by default for saved systems. Enable it only when you intend to run one-time service-account setup.";
    }
    if (elements.setupEsxiHostPrepFile) {
      elements.setupEsxiHostPrepFile.value = "";
    }
    if (elements.setupEsxiHostPrepFileLabel) {
      elements.setupEsxiHostPrepFileLabel.textContent = "No file selected";
    }
    if (elements.setupEsxiHostPrepResult) {
      elements.setupEsxiHostPrepResult.textContent = "Upload a .zip or .vib first.";
    }
    if (elements.setupEsxiHostPrepOutcome) {
      elements.setupEsxiHostPrepOutcome.textContent = "";
    }
    if (elements.setupEsxiHostPrepDetail) {
      elements.setupEsxiHostPrepDetail.textContent = "";
    }
    state.setupDirty = false;
    if (elements.setupResult) {
      elements.setupResult.textContent = "Saved systems appear after the main UI next handles a page or API request.";
    }
    syncPlatformHelp();
    syncVerifySslHelp();
    syncTlsServerNameHelp();
    renderTlsServerNameSuggestions();
    syncTlsTrustStatus();
    syncApiSecretReentry();
    renderProfileOptions();
    renderProfilePreview();
    renderProfileCatalog();
    renderQuantastorHaSection();
    renderStorageViews();
    renderTlsInspection();
    syncBmcFields();
    syncSshFields();
    updateCreateButton();
    renderExistingSystems();
    scheduleSudoersPreviewRefresh(0);
  }

  function loadSystemIntoForm(system) {
    if (!system) {
      return;
    }
    retireAdminEditorControls();
    state.setupEditorGeneration = (state.setupEditorGeneration || 0) + 1;
    state.setupDirty = false;
    state.loadedSystemId = system.id || null;
    state.trustedLeafPath = null;
    state.selectedExistingSystemId = system.id || state.selectedExistingSystemId;
    state.selectedProfileId = system.default_profile_id || "";
    state.haNodes = normalizeHaNodes(system.ha_nodes || []);
    state.haNodesLoading = false;
    state.viewOrder = Array.isArray(system.view_order) ? [...system.view_order] : [];
    state.autoStorageViews = system.auto_storage_views !== false;
    // Both selects still hold the previous system's choices. Clear them before
    // the storage views render, so Add a view takes this system's default (#952).
    if (elements.setupProfile) {
      elements.setupProfile.value = "";
    }
    if (elements.setupStorageViewTemplate) {
      elements.setupStorageViewTemplate.value = "";
    }
    replaceStorageViewState(system.storage_views || []);
    if (elements.setupSystemLabel) {
      elements.setupSystemLabel.value = system.label || system.id || "";
    }
    if (elements.setupSystemId) {
      elements.setupSystemId.value = system.id || "";
    }
    if (elements.setupPlatform) {
      elements.setupPlatform.value = system.platform || "core";
    }
    if (elements.setupProxmoxToken) elements.setupProxmoxToken.value = system.token_id || "";
    if (elements.setupProxmoxPin) elements.setupProxmoxPin.value = system.tls_leaf_sha256 || "";
    renderProfileOptions();
    if (elements.setupProfile) {
      elements.setupProfile.value = state.selectedProfileId;
    }
    if (elements.setupMakeDefault) {
      elements.setupMakeDefault.checked = Boolean(system.is_default);
    }
    if (elements.setupTruenasHost) {
      elements.setupTruenasHost.value = system.truenas_host || "";
    }
    if (elements.setupVerifySsl) {
      elements.setupVerifySsl.checked = Boolean(system.verify_ssl);
    }
    if (elements.setupTlsCaBundlePath) {
      elements.setupTlsCaBundlePath.value = system.tls_ca_bundle_path || "";
    }
    if (elements.setupTlsServerName) {
      elements.setupTlsServerName.value = system.tls_server_name || "";
    }
    if (elements.setupEnclosureFilter) {
      elements.setupEnclosureFilter.value = system.enclosure_filter || "";
    }
    redactSecretFields(system);
    if (elements.setupApiUser) {
      elements.setupApiUser.value = system.api_user || "";
    }
    if (elements.setupBmcEnabled) {
      elements.setupBmcEnabled.checked = Boolean(system.bmc_enabled);
    }
    if (elements.setupBmcHost) {
      elements.setupBmcHost.value = system.bmc_host || "";
    }
    if (elements.setupBmcUsername) {
      elements.setupBmcUsername.value = system.bmc_username || "";
    }
    if (elements.setupBmcVerifySsl) {
      elements.setupBmcVerifySsl.checked = Boolean(system.bmc_verify_ssl);
    }
    if (elements.setupBmcTimeoutSeconds) {
      elements.setupBmcTimeoutSeconds.value = String(system.bmc_timeout_seconds || 15);
    }
    if (elements.setupSshEnabled) {
      elements.setupSshEnabled.checked = Boolean(system.ssh_enabled);
    }
    if (elements.setupHaEnabled) {
      elements.setupHaEnabled.checked = Boolean(system.ha_enabled);
    }
    if (elements.setupSshHost) {
      elements.setupSshHost.value = system.ssh_host || "";
    }
    if (elements.setupSshUser) {
      elements.setupSshUser.value = system.ssh_user || "";
      state.sshUserEdited = true;
      state.sshUserAutoPlatform =
        String(system.ssh_user || "").trim() === recommendedSshUserForPlatform(system.platform || "core")
          ? String(system.platform || "core").toLowerCase()
          : null;
    }
    if (elements.setupSshPort) {
      elements.setupSshPort.value = String(system.ssh_port || 22);
    }
    if (elements.setupSshStrictHostKey) {
      elements.setupSshStrictHostKey.checked = system.ssh_strict_host_key_checking !== false;
    }
    if (elements.setupSshCommands) {
      loadSshCommandState(elements.setupSshCommands, system);
      state.sshCommandsAutoPlatform = null;
    }
    if (elements.setupBootstrapHost) {
      elements.setupBootstrapHost.value = "";
      if (typeof autoBootstrapHosts !== "undefined") autoBootstrapHosts.delete(elements.setupBootstrapHost);
      if (elements.setupBootstrapCleanup) elements.setupBootstrapCleanup.checked = false;
    }
    if (elements.setupBootstrapEnabled) {
      elements.setupBootstrapEnabled.checked = false;
    }
    if (elements.setupBootstrapUser) {
      elements.setupBootstrapUser.value = "root";
    }
    if (elements.setupBootstrapInstallSudo) {
      elements.setupBootstrapInstallSudo.checked = true;
    }
    if (elements.setupBootstrapAllowWrites) {
      elements.setupBootstrapAllowWrites.checked = false;
    }
    if (elements.setupBootstrapPassword) {
      elements.setupBootstrapPassword.value = "";
    }
    if (elements.setupBootstrapKeyPath) {
      elements.setupBootstrapKeyPath.value = "";
    }
    if (elements.setupBootstrapServiceHome) {
      elements.setupBootstrapServiceHome.value = "";
    }
    if (elements.setupEsxiHostPrepFile) {
      elements.setupEsxiHostPrepFile.value = "";
    }
    if (elements.setupEsxiHostPrepFileLabel) {
      elements.setupEsxiHostPrepFileLabel.textContent = "No file selected";
    }
    if (elements.setupEsxiHostPrepOutcome) {
      elements.setupEsxiHostPrepOutcome.textContent = "";
    }
    if (elements.setupEsxiHostPrepDetail) {
      elements.setupEsxiHostPrepDetail.textContent = "";
    }
    clearTlsInspection();
    state.lastTlsValidation = null;
    if (elements.setupTlsCaFile) {
      elements.setupTlsCaFile.value = "";
    }
    if (elements.setupTlsCaFileLabel) {
      elements.setupTlsCaFileLabel.textContent = "No file selected";
    }
    if (elements.setupTlsImportResult) {
      elements.setupTlsImportResult.textContent = system.tls_ca_bundle_path
        ? `Extra certificate file: ${system.tls_ca_bundle_path}`
        : "Import your own CA certificate if your NAS uses one.";
    }
    syncTlsTrustStatus();
    syncApiSecretReentry();
    void refreshSavedTlsTrustStatus(system);
    loadSetupSshKey(system);
    syncPlatformHelp();
    syncVerifySslHelp();
    syncTlsServerNameHelp();
    renderTlsServerNameSuggestions();
    renderProfilePreview();
    renderProfileCatalog();
    renderQuantastorHaSection();
    renderTlsInspection();
    syncBmcFields();
    syncSshFields();
    updateCreateButton();
    renderExistingSystems();
    scheduleSudoersPreviewRefresh(0);
    if (elements.setupResult) {
      elements.setupResult.textContent = `Loaded ${system.label || system.id}. Save with the same system id to update it in place, or change the id to create a copy.`;
    }
    void fetchLiveEnclosures({ quiet: true });
    void fetchStorageViewCandidates({ quiet: true });
  }

  function collectSetupPayload({ preserveRedactedSecrets = false } = {}) {
    const platform = elements.setupPlatform?.value || "core";
    const sshEnabled = Boolean(elements.setupSshEnabled?.checked);
    const sshHost = normalizeConnectionHost(elements.setupSshHost?.value) || null;
    const sshKeyMode = normalizeKeyMode(elements.setupSshKeyMode?.value);
    // A key that is still to be created has no path; the box can hold another key's (#1971).
    const sshKeyPath = sshKeyMode === "none"
      ? ""
      : (sshKeyMode !== "generate" && elements.setupSshKeyPath?.value?.trim() || null);
    const bmcHost = normalizeConnectionHost(elements.setupBmcHost?.value) || null;
    const bmcEnabled = setupPlatformUsesBmcOnlyHost(platform) || Boolean(elements.setupBmcEnabled?.checked);
    const sshUser = elements.setupSshUser?.value?.trim() || null;
    const normalizedSystemId = elements.setupSystemId?.value?.trim() || null;
    const loadedSystem = isEditingLoadedSystem() ? getSystemById(state.loadedSystemId) : null;
    const apiHost = elements.setupTruenasHost?.value?.trim() || "";
    const primaryHost = apiHost
      || (setupPlatformUsesSshOnlyHost(platform) ? (sshHost || "") : "")
      || (setupPlatformUsesBmcOnlyHost(platform) ? (bmcHost || "") : "");
    return {
      system_id: normalizedSystemId,
      label: elements.setupSystemLabel?.value?.trim() || "",
      platform,
      truenas_host: primaryHost,
      api_key: collectSecretField(elements.setupApiKey, loadedSystem, "api_key_configured", "api_key", {
        preserve: preserveRedactedSecrets,
        trim: true,
      }),
      api_user: elements.setupApiUser?.value?.trim() || null,
      api_password: collectSecretField(elements.setupApiPassword, loadedSystem, "api_password_configured", "api_password", {
        preserve: preserveRedactedSecrets,
      }),
      verify_ssl: Boolean(elements.setupVerifySsl?.checked),
      tls_ca_bundle_path: elements.setupTlsCaBundlePath?.value?.trim() ?? null,
      tls_pin_leaf: draftPinsLeaf(),
      tls_server_name: elements.setupTlsServerName?.value?.trim() ?? null,
      enclosure_filter: elements.setupEnclosureFilter?.value?.trim() || null,
      ssh_enabled: sshEnabled,
      ssh_host: sshHost,
      ha_enabled: currentSetupPlatform() === "quantastor" && Boolean(elements.setupHaEnabled?.checked),
      ha_nodes: currentSetupPlatform() === "quantastor" && Boolean(elements.setupHaEnabled?.checked)
        ? currentQuantastorHaNodes()
        : [],
      ssh_port: Number(elements.setupSshPort?.value) || 22,
      ssh_user: sshUser,
      // Omission preserves an unbound or unavailable selection on unrelated
      // edits. Password only still sends an explicit empty string.
      ssh_key_path: loadedSystem && ["reuse", "generate"].includes(sshKeyMode) && !sshKeyPath ? undefined : sshKeyPath,
      ssh_password: collectSecretField(elements.setupSshPassword, loadedSystem, "ssh_password_configured", "ssh_password", {
        preserve: preserveRedactedSecrets,
      }),
      ssh_sudo_password: platformSupportsSavedSudo()
        ? collectSecretField(elements.setupSshSudoPassword, loadedSystem, "ssh_sudo_password_configured", "ssh_sudo_password", {
            preserve: preserveRedactedSecrets,
          })
        : null,
      ssh_strict_host_key_checking: Boolean(elements.setupSshStrictHostKey?.checked),
      ssh_timeout_seconds: Number(loadedSystem?.ssh_timeout_seconds) || 15,
      ...collectSshCommandUpdate(elements.setupSshCommands, preserveRedactedSecrets),
      bmc_enabled: bmcEnabled,
      bmc_host: bmcEnabled ? bmcHost : null,
      bmc_username: elements.setupBmcUsername?.value?.trim() || null,
      bmc_password: collectSecretField(elements.setupBmcPassword, loadedSystem, "bmc_password_configured", "bmc_password", {
        preserve: preserveRedactedSecrets,
      }),
      bmc_verify_ssl: Boolean(elements.setupBmcVerifySsl?.checked),
      ...elements.bmcBays?.choice(),
      bmc_timeout_seconds: Number(elements.setupBmcTimeoutSeconds?.value) || 15,
      default_profile_id: elements.setupProfile?.value || null,
      // Generated views stay out of the saved config until the user changes them (#953).
      auto_storage_views: state.autoStorageViews !== false,
      storage_views: state.storageViews
        .filter((storageView) => !storageView.generated)
        .sort((left, right) => (Number(left.order) || 0) - (Number(right.order) || 0))
        .map((storageView) => ({
          id: storageView.id,
          label: storageView.label,
          kind: storageView.kind,
          template_id: storageView.template_id,
          profile_id: storageView.profile_id || null,
          enabled: Boolean(storageView.enabled),
          order: Number(storageView.order) || 10,
          render: {
            show_in_main_ui: Boolean(storageView.render?.show_in_main_ui),
            show_in_admin_ui: Boolean(storageView.render?.show_in_admin_ui),
            default_collapsed: Boolean(storageView.render?.default_collapsed),
          },
          binding: {
            mode: storageView.binding?.mode || "auto",
            target_system_id: storageView.binding?.target_system_id || null,
            enclosure_ids: Array.isArray(storageView.binding?.enclosure_ids) ? storageView.binding.enclosure_ids : [],
            pool_names: Array.isArray(storageView.binding?.pool_names) ? storageView.binding.pool_names : [],
            serials: Array.isArray(storageView.binding?.serials) ? storageView.binding.serials : [],
            pcie_addresses: Array.isArray(storageView.binding?.pcie_addresses) ? storageView.binding.pcie_addresses : [],
            device_names: Array.isArray(storageView.binding?.device_names) ? storageView.binding.device_names : [],
          },
          layout_overrides:
            (storageView.layout_overrides?.slot_labels && Object.keys(storageView.layout_overrides.slot_labels).length)
            || (storageView.layout_overrides?.slot_sizes && Object.keys(storageView.layout_overrides.slot_sizes).length)
              ? {
                  slot_labels: storageView.layout_overrides?.slot_labels || {},
                  slot_sizes: storageView.layout_overrides?.slot_sizes || {},
                }
              : null,
        })),
      view_order: draftViewOrder(),
      ...(platform === "proxmox" ? {
        token_id: elements.setupProxmoxToken?.value.trim(),
        tls_leaf_sha256: elements.setupProxmoxPin?.value.trim(),
        token_secret_file: null,
        verify_ssl: true, api_key: null, api_user: null, api_password: null, enclosure_filter: null,
        ssh_enabled: false, ssh_host: null, ssh_user: null, ssh_password: null, ssh_sudo_password: null,
        ssh_commands: [], ssh_commands_action: "default", ssh_commands_source_system_id: null,
        bmc_enabled: false, bmc_host: null, bmc_username: null, bmc_password: null,
        default_profile_id: null, storage_views: [], auto_storage_views: false, view_order: [],
      } : {}),
      replace_existing: Boolean(state.loadedSystemId && normalizedSystemId === state.loadedSystemId),
      // The system this payload was cloned FROM. Sent whenever a loaded system
      // is saved under a new id, whatever the operator did to the SSH command
      // box, so the server can inherit the loaded system's API dialect instead
      // of guessing from whoever else shares the endpoint. `resetSetupForm`
      // (Start Fresh) clears `state.loadedSystemId`, which clears this too.
      clone_source_system_id:
        state.loadedSystemId && normalizedSystemId !== state.loadedSystemId
          ? state.loadedSystemId
          : null,
      make_default: Boolean(elements.setupMakeDefault?.checked),
    };
  }

  function draftPinsLeaf() {
    const platform = elements.setupPlatform?.value || "core";
    const saved = state.loadedSystemId ? getSystemById(state.loadedSystemId) : null;
    const savedPath = saved?.tls_ca_bundle_path?.trim();
    const path = elements.setupTlsCaBundlePath?.value?.trim() ?? savedPath;
    return Boolean(path && elements.setupVerifySsl?.checked
      && ["core", "scale", "quantastor"].includes(platform)
      && (!saved || saved.platform === platform)
      && !/^http:\/\//i.test(elements.setupTruenasHost?.value?.trim())
      && (path === state.trustedLeafPath || (saved?.tls_pin_leaf && path === savedPath)));
  }

  // Programmatic edits do not emit input/change. Compare only submitted values,
  // synchronously around each mutation, so same-value suggestions remain no-ops.
  // Never retain this snapshot across an await or use it to replace visit/revision
  // ownership: changing away and back still advances setupDraftRevision.
  function setupDraftSnapshot() {
    // This is a local comparison, not a write: do not request secret-preservation sentinels.
    return JSON.stringify(collectSetupPayload());
  }

  function recordSetupDraftChange(before) {
    if (before !== setupDraftSnapshot()) {
      state.setupDirty = true;
      state.setupDraftRevision = (state.setupDraftRevision || 0) + 1;
      retireAdminEditorControls();
    }
  }

  // No credential snapshots: visits and monotonic revisions retire typed edits,
  // while the non-secret target also catches programmatic endpoint changes.
  function captureAdminEditorOperation(name, { builder = false, selection = false } = {}) {
    state.adminEditorOperationSeq = state.adminEditorOperationSeq || {};
    const sequence = (state.adminEditorOperationSeq[name] || 0) + 1;
    state.adminEditorOperationSeq[name] = sequence;
    const target = () => JSON.stringify([
      state.loadedSystemId, elements.setupSystemId?.value, elements.setupPlatform?.value,
      elements.setupTruenasHost?.value, elements.setupSshHost?.value, elements.setupSshUser?.value,
      elements.setupBootstrapHost?.value, elements.setupSshPort?.value, elements.setupProfile?.value,
      ...(selection ? [state.selectedExistingSystemId, elements.existingSystemSelect?.value,
        elements.existingSystemDeleteHistoryToggle?.checked] : []),
    ]);
    // Use raw builder fields, not readProfileBuilderDraft's catalog-dependent
    // fallbacks: a refreshed/deleted source profile is not a user edit.
    const builderDraft = () => JSON.stringify([state.loadedBuilderProfileId,
      ...Object.entries(elements).filter(([key, field]) => key.startsWith("profileBuilder")
        && field && "value" in field).map(([key, field]) => [key, field.value])]);
    const snapshot = () => ({ generation: state.setupEditorGeneration, revision: state.setupDraftRevision,
      target: target(), builderGeneration: state.profileBuilderGeneration,
      builderRevision: state.profileBuilderRevision,
      builderDraft: builder ? builderDraft() : null });
    let submitted = snapshot();
    const sameEditor = () => state.setupEditorGeneration === submitted.generation;
    const sameTarget = () => sameEditor() && target() === submitted.target;
    const owns = () => state.adminEditorOperationSeq[name] === sequence
      && sameTarget()
      && state.setupDraftRevision === submitted.revision
      && (!builder || (state.profileBuilderGeneration === submitted.builderGeneration
        && state.profileBuilderRevision === submitted.builderRevision
        && builderDraft() === submitted.builderDraft));
    // Only call after an admitted, synchronous change made by this operation.
    return { owns, sameEditor, sameTarget, advance: () => { submitted = snapshot(); } };
  }

  function retireAdminEditorControls({ builderOnly = false } = {}) {
    // Retire loading synchronously on navigation/edit, never from a stale
    // finalizer. A later operation can then acquire these controls itself.
    if (!builderOnly) {
      elements.bmcBays?.retire();
      state.haNodesLoading = false;
      if (elements.setupDiscoverHaNodesButton) {
        elements.setupDiscoverHaNodesButton.disabled = Boolean(state.sessionStopped)
          || currentSetupPlatform() !== "quantastor" || !elements.setupHaEnabled?.checked;
      }
      if (elements.setupPreflightResult) elements.setupPreflightResult.hidden = true;
      for (const button of [elements.setupTrustHostKey, elements.setupReplaceHostKey]) {
        if (button) { button.classList.add("hidden"); button.onclick = null; }
      }
      if (elements.setupBootstrapCleanupHint) elements.setupBootstrapCleanupHint.hidden = true;
      for (const control of [elements.setupBootstrapButton, elements.setupPreflightButton]) {
        if (control) control.disabled = Boolean(state.sessionStopped) || !bootstrapEnabledForSession();
      }
      if (elements.setupBootstrapKeyProblem?.textContent) elements.setupBootstrapButton.disabled = true;
      for (const control of [
        elements.setupInspectTlsButton,
        elements.setupTrustRemoteTlsButton,
        elements.setupAddPinnedTlsButton,
        elements.setupTlsImportCaButton,
      ]) {
        if (control) control.disabled = Boolean(state.sessionStopped);
      }
      const selectedId = elements.existingSystemSelect?.value || state.selectedExistingSystemId;
      const selected = state.systems?.some((system) => system.id === selectedId);
      for (const control of [elements.existingSystemDeleteButton, elements.existingSystemDeleteHistoryToggle]) {
        if (control) control.disabled = !selected || Boolean(state.sessionStopped);
      }
    }
    if (elements.profileBuilderSaveButton) elements.profileBuilderSaveButton.disabled = Boolean(state.sessionStopped);
    if (elements.profileBuilderDeleteButton) {
      const loadedProfile = state.loadedBuilderProfileId ? getProfileById(state.loadedBuilderProfileId) : null;
      elements.profileBuilderDeleteButton.disabled = Boolean(state.sessionStopped)
        || !loadedProfile?.is_custom || profileReferenceCount(loadedProfile) > 0;
    }
  }

  function recordAdminEditorOutcome(operation, target, outcome) {
    // Keep only target/status, not credentials, raw provisioning output or a
    // foreign operation's result in the currently visible form.
    state.adminEditorOutcomes = state.adminEditorOutcomes || {};
    state.adminEditorOutcomes[operation] = { target, outcome };
  }

  async function discoverQuantastorHaNodes() {
    if (currentSetupPlatform() !== "quantastor" || !elements.setupHaEnabled?.checked) {
      setBanner("Turn on the QuantaStor HA option first.", "error");
      return;
    }
    syncHaNodesFromInputs();
    const setupPayload = collectSetupPayload({ preserveRedactedSecrets: true });
    if (!setupPayload.api_password) {
      setBanner("Enter the QuantaStor API password to load nodes. Admin can't use credentials supplied only to the main UI.", "error");
      elements.setupApiPassword?.focus();
      return;
    }
    state.haNodesLoading = true;
    renderQuantastorHaSection();
    const owner = captureAdminEditorOperation("ha-discovery");
    renderStorageViews();
    try {
      const payload = await fetchJson("/api/admin/system-setup/quantastor-nodes", {
        method: "POST",
        validateResult: validHaNodesResult,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          system_id: setupPayload.replace_existing ? setupPayload.system_id : null,
          new_system: !setupPayload.replace_existing,
          truenas_host: setupPayload.truenas_host,
          api_user: setupPayload.api_user,
          api_password: setupPayload.api_password,
          verify_ssl: setupPayload.verify_ssl,
          tls_ca_bundle_path: setupPayload.tls_ca_bundle_path,
          tls_pin_leaf: setupPayload.tls_pin_leaf,
          tls_server_name: setupPayload.tls_server_name,
          ssh_enabled: setupPayload.ssh_enabled,
          ssh_host: setupPayload.ssh_host,
          ssh_port: setupPayload.ssh_port,
          ssh_user: setupPayload.ssh_user,
          ssh_key_path: setupPayload.ssh_key_path,
          ssh_password: setupPayload.ssh_password,
          ssh_strict_host_key_checking: setupPayload.ssh_strict_host_key_checking,
          ssh_timeout_seconds: setupPayload.ssh_timeout_seconds,
          ha_nodes: setupPayload.ha_nodes,
        }),
      });
      requireMutationResult(validHaNodesResult(payload), "QuantaStor node discovery");
      recordAdminEditorOutcome("ha-discovery", setupPayload.system_id, "success");
      if (!owner.owns()) return;
      const draftBefore = setupDraftSnapshot();
      state.haNodes = normalizeHaNodes(payload.nodes);
      recordSetupDraftChange(draftBefore);
      owner.advance();
      renderQuantastorHaSection();
      renderStorageViews();
      const hostDiscovery = payload.host_discovery || {};
      const hostNote = hostDiscovery.message ? ` ${hostDiscovery.message}` : "";
      setBanner(
        `Loaded ${state.haNodes.length} node${state.haNodes.length === 1 ? "" : "s"} from QuantaStor.${hostNote}`,
        hostDiscovery.attempted && hostDiscovery.ok === false ? "info" : "success"
      );
    } catch (error) {
      recordAdminEditorOutcome("ha-discovery", setupPayload.system_id, error.adminOutcome || "error");
      if (owner.owns()) setBanner(describeMutationFailure("QuantaStor node discovery", error), "error");
    } finally {
      if (owner.owns()) {
        state.haNodesLoading = false;
        renderQuantastorHaSection();
      }
    }
  }

  function resolveBootstrapServiceKey() {
    const mode = normalizeKeyMode(elements.setupSshKeyMode?.value);
    if (mode === "generate") {
      throw new Error("Generate the SSH key pair first, then run the one-time bootstrap.");
    }
    if (mode === "none") {
      throw new Error("Password only (no key) does not provide a service key for bootstrap. Under SSH Key Source, choose “Use an existing key” or “Type a path”.");
    }
    const manualPath = elements.setupSshKeyPath?.value?.trim() || "";
    const selectedKey = mode === "reuse" ? getSshKeyByName(elements.setupSshExistingKey?.value)
      : state.sshKeys.find((key) => key.source === "external" && manualPath
        && [key.runtime_private_path, key.admin_key_path, key.public_path].includes(manualPath));
    if (selectedKey?.name) {
      const external = selectedKey.source === "external";
      return {
        service_key_source: external ? "external" : "managed",
        service_key_name: selectedKey.name,
        service_key_path: external ? selectedKey.admin_key_path : selectedKey.runtime_private_path || selectedKey.private_path || null,
        service_public_key: selectedKey.public_key || null,
      };
    }
    if (mode === "reuse") {
      throw new Error("Choose an existing SSH key pair before running the bootstrap.");
    }
    if (!manualPath) {
      throw new Error("Enter the SSH key path that should be installed for the final service account.");
    }
    return {
      service_key_name: null,
      service_key_path: manualPath,
      service_public_key: null,
    };
  }

  function collectBootstrapPayload() {
    if (!bootstrapEnabledForSession()) {
      throw new Error("Enable One-Time Bootstrap before running bootstrap on this host.");
    }
    const setupPayload = collectSetupPayload();
    if (!platformSupportsBootstrap(setupPayload.platform)) {
      throw new Error(
        setupPlatformUsesBmcOnlyHost(setupPayload.platform)
          ? BMC_ONLY_BOOTSTRAP_NOTE
          : "VMware ESXi does not use the one-time Linux service-account bootstrap path."
      );
    }
    if (!setupPayload.ssh_enabled) {
      throw new Error("Turn on SSH first so the new user has a host and login to go with it.");
    }
    if (!setupPayload.ssh_user) {
      throw new Error("An SSH user is required before running the one-time bootstrap.");
    }
    const bootstrapHost = normalizeConnectionHost(
      elements.setupBootstrapHost?.value?.trim() || setupPayload.ssh_host || suggestedConnectionHost()
    ).toLowerCase();
    if (!bootstrapHost) {
      throw new Error("Enter an SSH host before running the one-time bootstrap.");
    }
    return {
      platform: setupPayload.platform,
      system_id: setupPayload.replace_existing ? setupPayload.system_id : null,
      new_system: !setupPayload.replace_existing,
      host: bootstrapHost,
      port: setupPayload.ssh_port || 22,
      bootstrap_user: elements.setupBootstrapUser?.value?.trim() || "root",
      bootstrap_password: elements.setupBootstrapPassword?.value || null,
      bootstrap_key_path: elements.setupBootstrapKeyPath?.value?.trim() || null,
      bootstrap_strict_host_key_checking: Boolean(setupPayload.ssh_strict_host_key_checking),
      timeout_seconds: 15,
      service_user: setupPayload.ssh_user,
      service_shell: "/bin/sh",
      service_home: setupPayload.platform === "core"
        ? elements.setupBootstrapServiceHome?.value?.trim() || null
        : null,
      install_sudo_rules: Boolean(elements.setupBootstrapInstallSudo?.checked),
      allow_write_commands: Boolean(
        elements.setupBootstrapInstallSudo?.checked
        && elements.setupBootstrapAllowWrites?.checked
      ),
      remove_other_sudo_grants: Boolean(elements.setupBootstrapCleanup?.checked && !elements.setupBootstrapCleanup.disabled),
      ...collectBootstrapSudoCommandPayload(),
      ...resolveBootstrapServiceKey(),
    };
  }

  function collectEsxiHostPrepInstallPayload() {
    const setupPayload = collectSetupPayload({ preserveRedactedSecrets: true });
    if (!platformSupportsEsxiHostPrep(setupPayload.platform)) {
      throw new Error("ESXi host prep is only available for VMware ESXi systems.");
    }
    if (!setupPayload.ssh_enabled) {
      throw new Error("Turn on SSH first so the app can reach the ESXi host.");
    }
    if (!setupPayload.ssh_host) {
      throw new Error("Enter the ESXi SSH host before running host prep.");
    }
    if (!setupPayload.ssh_user) {
      throw new Error("Enter the ESXi SSH user before running host prep.");
    }
    if (!setupPayload.ssh_password && !setupPayload.ssh_key_path) {
      throw new Error("Provide either the ESXi SSH password or key path before running host prep.");
    }
    const selectedPackage = getSelectedEsxiHostPrepPackage();
    if (!selectedPackage?.token) {
      throw new Error("Choose a staged ESXi package before running host prep.");
    }
    const requestedTimeout = Number(setupPayload.ssh_timeout_seconds) || 15;
    return {
      system_id: setupPayload.replace_existing ? setupPayload.system_id : null,
      new_system: !setupPayload.replace_existing,
      host: setupPayload.ssh_host,
      port: setupPayload.ssh_port || 22,
      user: setupPayload.ssh_user,
      key_path: setupPayload.ssh_key_path || null,
      password: setupPayload.ssh_password || null,
      strict_host_key_checking: Boolean(setupPayload.ssh_strict_host_key_checking),
      timeout_seconds: Math.max(requestedTimeout, 120),
      upload_token: selectedPackage.token,
    };
  }

  async function readJsonResponse(response, signal) {
    // A proxy in front of Admin can refuse a request in its own words (#1863).
    const refused = response.status >= 400;
    const plainText = refused && /^text\/plain\b/i.test(response.headers?.get?.("Content-Type") || "");
    let refusal = "";
    let payload;
    try {
      if (plainText) refusal = (await response.text()).replace(/\s+/g, " ").trim().slice(0, 300);
      else payload = await response.json();
    } catch (_) {
      payload = null;
    }
    if (signal?.aborted) {
      throw signal.reason;
    }
    if (!payload || typeof payload !== "object" || Array.isArray(payload) || !Object.keys(payload).length) {
      const rawId = validatedRequestId(response.headers?.get?.("X-Request-ID"));
      const requestId = rawId ? ` (request id ${rawId})` : "";
      const error = new Error(refused
        ? `HTTP ${response.status}${refusal ? ` (${refusal})` : " without a readable reason"}. If a proxy in front of Admin sent this, ask the person who runs it.${requestId}`
        : `Invalid JSON response (${response.status || "unknown status"}). Check the admin connection.${requestId}`);
      error.requestId = requestId;
      throw error;
    }
    return payload;
  }

  function restartFailureKeys(failures) {
    if (!failures || typeof failures !== "object") {
      return "";
    }
    return Object.keys(failures).filter(Boolean).join(",");
  }

  function maintenanceKeys(value) {
    const items = Array.isArray(value) ? value : String(value || "").split(",");
    return items.map((item) => String(item || "").trim()).filter((item) => item && item !== "none");
  }

  function serviceName(key) {
    const normalized = String(key || "").trim();
    if (normalized === "ui") {
      return "main UI";
    }
    if (normalized === "history") {
      return "history collector";
    }
    const containers = Array.isArray(state.runtime?.containers) ? state.runtime.containers : [];
    const container = containers.find((item) => String(item?.key || "") === normalized);
    return String(container?.label || normalized || "service");
  }

  function describeServices(keys) {
    const names = keys.map((key) => `the ${serviceName(key)}`);
    if (names.length <= 1) {
      return names.join("");
    }
    return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
  }

  function createServiceActionButton(containerKey, action, label) {
    const button = document.createElement("button");
    button.className = "button secondary small";
    button.type = "button";
    button.textContent = label;
    button.disabled = Boolean(state.sessionStopped);
    button.addEventListener("click", () => {
      button.disabled = true;
      void confirmRuntimeAction(containerKey, action, button).finally(() => {
        button.disabled = Boolean(state.sessionStopped);
      });
    });
    return button;
  }

  function describeMaintenanceOutcome({ stopped, restarted, failures } = {}) {
    const failedKeys = maintenanceKeys(failures);
    const restartedKeys = maintenanceKeys(restarted);
    const stoppedKeys = maintenanceKeys(stopped);
    const stillPausedKeys = stoppedKeys.filter((key) => !restartedKeys.includes(key) && !failedKeys.includes(key));
    if (failedKeys.length) {
      return {
        ok: false,
        sentence: `${describeServices(failedKeys)} did not start again.`,
        startKeys: failedKeys,
      };
    }
    if (stillPausedKeys.length) {
      return {
        ok: false,
        sentence: `${describeServices(stillPausedKeys)} ${stillPausedKeys.length === 1 ? "is" : "are"} still paused.`,
        startKeys: stillPausedKeys,
      };
    }
    if (restartedKeys.length) {
      return {
        ok: true,
        sentence: `${describeServices(restartedKeys)} ${restartedKeys.length === 1 ? "was" : "were"} paused and started again.`,
        startKeys: [],
      };
    }
    return { ok: true, sentence: "", startKeys: [] };
  }

  function renderMaintenanceResult(element, lead, outcome) {
    if (!element) {
      return;
    }
    if (outcome.ok) {
      element.textContent = outcome.sentence
        ? `${lead}. ${capitalize(outcome.sentence)}`
        : `${lead}.`;
      return;
    }
    element.textContent = `${lead}, but ${outcome.sentence}`;
    if (state.runtime?.available === false) return;
    outcome.startKeys.forEach((key) => {
      element.append(" ", createServiceActionButton(key, "start", `Start ${serviceName(key)}`));
    });
  }

  function capitalize(text) {
    const value = String(text || "");
    return value ? value[0].toUpperCase() + value.slice(1) : value;
  }

  function renderSaveResult(element, detail, payload = {}) {
    if (payload?.runtime) {
      state.runtime = payload.runtime;
      renderRuntimeCards();
    }
    if (!element) {
      return;
    }
    element.textContent = String(detail || "Saved.");
    const restartKeys = maintenanceKeys(payload?.restart_required);
    if (restartKeys.includes("ui") && state.runtime?.available !== false) {
      element.append(" ", createServiceActionButton("ui", "restart", "Restart main UI now"));
    }
  }

  function describeApiError(detail) {
    // Self-contained on purpose: tests load this function on its own.
    const fieldLabels = {
      label: "Name",
      system_id: "System ID",
      platform: "Platform",
      truenas_host: "Host",
      api_key: "API key",
      api_user: "API user",
      api_password: "API password",
      verify_ssl: "Check the HTTPS certificate",
      tls_ca_bundle_path: "Extra certificate file",
      tls_server_name: "Name on the certificate",
      enclosure_filter: "Enclosure filter",
      timeout_seconds: "Timeout",
      ssh_enabled: "Use SSH",
      ssh_host: "SSH host",
      ssh_port: "SSH port",
      ssh_user: "SSH user",
      ssh_key_path: "SSH key path",
      ssh_password: "SSH password",
      ssh_sudo_password: "Sudo password",
      ssh_timeout_seconds: "SSH timeout",
      ssh_commands: "SSH commands",
      ha_enabled: "HA pair",
      ha_nodes: "HA nodes",
      bmc_enabled: "Management controller",
      bmc_host: "Management controller host",
      bmc_username: "Management controller user",
      bmc_password: "Management controller password",
      bmc_timeout_seconds: "Management controller timeout",
      default_profile_id: "Chassis layout",
      storage_views: "Storage views",
      make_default: "Show this system first",
      values: "Timing values",
      included_paths: "Included items",
      packaging: "File format",
      passphrase: "Passphrase",
      encrypt: "Encrypt",
    };
    const describeLocation = (loc) => (Array.isArray(loc) ? loc : [])
      .map((part) => String(part))
      .filter((part) => part && !["body", "query", "path", "header"].includes(part))
      .map((part) => fieldLabels[part] || (/^\d+$/.test(part) ? `item ${Number(part) + 1}` : part.replace(/_/g, " ")))
      .join(" > ");
    const withLogHint = (message) => {
      const text = String(message || "").trim();
      if (typeof state !== "undefined" && state.runtime?.mode === "kubernetes") return text;
      return /see admin logs\.?$/i.test(text)
        ? `${text.replace(/\.?$/, ".")} Run \`docker compose logs enclosure-admin\` for details.`
        : String(message || "");
    };
    if (detail === undefined || detail === null || detail === "") {
      return "";
    }
    if (Array.isArray(detail)) {
      return detail
        .map((item) => {
          if (item && typeof item === "object") {
            const location = describeLocation(item.loc);
            const message = item.msg ? String(item.msg) : JSON.stringify(item);
            return location ? `${location}: ${message}` : message;
          }
          return String(item);
        })
        .join("; ");
    }
    if (detail && typeof detail === "object") {
      if (detail.msg) {
        return withLogHint(detail.msg);
      }
      return JSON.stringify(detail);
    }
    return withLogHint(detail);
  }

  // Only a server-issued correlation id is ever shown: 32 lowercase hex digits,
  // the shape app/request_context.py mints. Anything else (raw HTML, a value a
  // caller invented) is dropped rather than rendered beside the error.
  const SERVER_REQUEST_ID_PATTERN = /^[0-9a-f]{32}$/;

  function validatedRequestId(value) {
    const candidate = String(value ?? "").trim();
    return SERVER_REQUEST_ID_PATTERN.test(candidate) ? candidate : "";
  }

  function describeRequestFailure(payload, response) {
    const detail =
      describeApiError(payload?.detail) || `Request failed with ${response?.status ?? "no status"}`;
    const requestId =
      validatedRequestId(payload?.request_id) ||
      validatedRequestId(response?.headers?.get?.("X-Request-ID"));
    return requestId ? `${detail} (request id ${requestId})` : detail;
  }

  // An admin failure is one of three things the operator has to act on
  // differently (#418):
  //   "transport"  - the request did not reach the sidecar, so nothing changed;
  //   "validation" - the sidecar read the request and rejected the input;
  //   "unknown"    - a mutation whose result the client cannot determine, so
  //                  the current state has to be re-read before a retry.
  // Anything else stays "error": a definite server-side refusal.
  function isMutatingRequest(options) {
    const method = String(options?.method || "GET").toUpperCase();
    return method !== "GET" && method !== "HEAD" && method !== "OPTIONS";
  }

  function browserIsOffline() {
    return typeof navigator !== "undefined" && navigator?.onLine === false;
  }

  function adminRequestError(message, outcome) {
    const error = new Error(message);
    error.adminOutcome = outcome;
    // Read by executeRuntimeAction alongside its own timeout flag,
    // runtimeActionOutcomeUnknown, so both land on the "status unknown" path.
    error.outcomeUnknown = outcome === "unknown";
    return error;
  }

  function classifyTransportFailure(mutating, requestDispatched) {
    // Only transport's dispatch marker can prove a request was not sent.
    // navigator.onLine is advisory, including for reachable LAN services.
    return mutating && requestDispatched !== false ? "unknown" : "transport";
  }

  function describeTransportFailure(outcome, offlineHint) {
    if (outcome === "unknown") {
      return "Admin could not be reached after the request was sent, so it is unknown whether the change was applied. Refresh to check before retrying.";
    }
    if (offlineHint) {
      return "Admin could not be reached. The browser reports being offline; check the local connection and that Admin is running, then retry.";
    }
    return "Admin could not be reached, so nothing was changed. Check that it is running, then retry.";
  }

  function classifyResponseFailure(status, mutating) {
    // 400/422 are the sidecar's own input rejections: the request arrived and
    // was understood, so the operator has to fix the input, not the transport.
    if (status === 400 || status === 422) {
      return "validation";
    }
    // A mutation that fails without a decided status leaves the change in
    // doubt; a 4xx refusal other than the two above is decided.
    if (mutating && (status >= 500 || status === 408 || !status)) {
      return "unknown";
    }
    return "error";
  }

  function describeResponseFailure(detail, outcome) {
    if (outcome === "unknown") {
      return `${detail} The change may or may not have been applied; re-check the current state before retrying.`;
    }
    if (outcome === "validation") {
      return `${detail} Correct the submitted values and try again.`;
    }
    return detail;
  }

  // A 2xx mutation response is only a success when it carries the result the
  // route promises. Anything else leaves the write in doubt (#411): the change
  // may already be applied, so it is reported as unknown, never as success.
  function requireMutationResult(valid, what) {
    if (!valid) {
      throw adminRequestError(
        `The ${what} response was incomplete. The change may or may not have been applied; re-check the current state before retrying.`,
        "unknown"
      );
    }
  }

  function isNonEmptyString(value) {
    return typeof value === "string" && value.trim() !== "";
  }

  function validSystemSaveResult(result) {
    return Boolean(result && result.ok === true && result.system
      && isNonEmptyString(result.system.id) && typeof result.system.label === "string"
      && Array.isArray(result.systems));
  }

  function validDemoSystemResult(result) {
    return validSystemSaveResult(result) && Boolean(result.profile
      && isNonEmptyString(result.profile.id) && Array.isArray(result.profiles));
  }

  function validProfileSaveResult(result) {
    return Boolean(result && result.ok === true && result.profile
      && isNonEmptyString(result.profile.id) && Array.isArray(result.profiles));
  }

  function validSystemDeleteResult(result, systemId, purgeHistory) {
    const purge = result?.history_purge;
    return Boolean(result && result.ok === true && result.system_id === systemId
      && typeof result.deleted_label === "string" && Array.isArray(result.systems)
      && result.systems.every((system) => system && isNonEmptyString(system.id)
        && system.id !== systemId && typeof system.label === "string")
      && (result.default_system_id === null || (isNonEmptyString(result.default_system_id)
        && result.systems.some((system) => system.id === result.default_system_id)))
      && purge && purge.requested === purgeHistory && typeof purge.ok === "boolean"
      && typeof purge.detail === "string"
      && (purge.summary === null || (purge.summary && Number.isInteger(purge.summary.total_rows)
        && purge.summary.total_rows >= 0))
      && (!purge.requested || !purge.ok || purge.summary !== null));
  }

  function validBootstrapResult(result, submitted) {
    // account_bootstrap.py can return HTTP 200/ok:false after account setup
    // when the requested sudo policy is unverified. That is not a refusal.
    return Boolean(result && typeof result.ok === "boolean" && result.host === submitted.host
      && result.platform === submitted.platform && result.service_user === submitted.service_user
      && typeof result.sudo_rules_installed === "boolean"
      && typeof result.write_rules_installed === "boolean"
      && isNonEmptyString(result.key_source)
      && isNonEmptyString(result.detail)
      && (result.authorized_keys_path === null || isNonEmptyString(result.authorized_keys_path))
      && result.ok === (!submitted.install_sudo_rules || result.sudo_rules_installed)
      && (!result.sudo_rules_installed || submitted.install_sudo_rules)
      && (result.write_unavailable_reason === "no_ses_slots"
        ? ["linux", "quantastor"].includes(submitted.platform) && submitted.allow_write_commands
          && result.sudo_rules_installed && !result.write_rules_installed
        : result.write_unavailable_reason == null && result.write_rules_installed === Boolean(
          submitted.install_sudo_rules && submitted.allow_write_commands && result.sudo_rules_installed
        )));
  }

  function validGeneratedKeyResult(result, name) {
    return Boolean(result && result.ok === true && result.key?.name === name
      && isNonEmptyString(result.key.runtime_private_path) && Array.isArray(result.keys)
      && result.keys.every((key) => key && isNonEmptyString(key.name))
      && result.keys.some((key) => key.name === name));
  }

  function validHaNodesResult(result) {
    return Boolean(result && result.ok === true && Array.isArray(result.nodes)
      && result.nodes.every((node) => node && typeof node.system_id === "string"
        && typeof node.label === "string" && (node.host === null || typeof node.host === "string"))
      && result.host_discovery && typeof result.host_discovery.attempted === "boolean"
      && typeof result.host_discovery.ok === "boolean");
  }

  function validProfileDeleteResult(result, profileId) {
    return Boolean(result && result.ok === true && result.profile_id === profileId
      && typeof result.deleted_label === "string" && Array.isArray(result.profiles)
      && result.profiles.every((profile) => profile && isNonEmptyString(profile.id) && profile.id !== profileId));
  }

  // Confirmed refusals say "failed"; an unknown outcome says so and keeps the
  // draft so the operator re-checks instead of saving the same change twice.
  function describeMutationFailure(action, error) {
    const message = error?.message || String(error);
    if (error?.adminOutcome === "unknown" || error?.outcomeUnknown) {
      return `${action} outcome is unknown. ${message} Draft retained.`;
    }
    return `${action} failed: ${message}`;
  }

  async function fetchJson(url, options = {}) {
    const { acceptPartialResult = null, validateResult = null, readOnly = false, ...requestOptions } = options;
    const mutating = !readOnly && isMutatingRequest(options);
    // An offline hint must not veto a request to a reachable local sidecar.
    const offlineHint = browserIsOffline();
    try {
      const { body } = await fetchOrReportStopped(url, {
        ...requestOptions,
        readBody: async (response, signal) => {
          let payload;
          try {
            payload = await readJsonResponse(response, signal);
          } catch (protocolError) {
            if (signal?.aborted || protocolError?.name === "AbortError") {
              throw protocolError;
            }
            // Headers do not decide a mutation whose body is malformed.
            const outcome = response?.ok
              ? (mutating ? "unknown" : "error")
              : classifyResponseFailure(response?.status, mutating);
            const error = adminRequestError(describeResponseFailure(protocolError.message, outcome), outcome);
            error.status = response?.status;
            error.requestId = protocolError.requestId;
            error.protocolError = true;
            throw error;
          }
          if (response.ok && validateResult) requireMutationResult(validateResult(payload), "submitted operation");
          if (!response.ok || (payload.ok === false && !acceptPartialResult?.(payload))) {
            const outcome = classifyResponseFailure(response?.status, mutating);
            const error = adminRequestError(
              describeResponseFailure(describeRequestFailure(payload, response), outcome), outcome
            );
            error.status = response.status;
            if (response.status === 400 && payload?.results?.[0]?.status === "fail") error.preflight = payload;
            error.cleanupState = payload?.state; // a decided refusal's fixed state, if the route gave one
            throw error;
          }
          return payload;
        },
      });
      return body;
    } catch (error) {
      // Keep the caller's cancellation API, distinct from deadline expiry.
      if (error?.name === "AbortError" || error?.adminOutcome) {
        throw error;
      }
      if (error?.timedOut) {
        if (mutating) {
          const unknown = adminRequestError(`${error.message} The change may or may not have been applied; re-check the current state before retrying.`, "unknown");
          unknown.timedOut = true;
          unknown.requestDispatched = error.requestDispatched;
          throw unknown;
        }
        error.adminOutcome = "transport";
        throw error;
      }
      const outcome = classifyTransportFailure(mutating, error.requestDispatched);
      const failure = adminRequestError(describeTransportFailure(outcome, offlineHint), outcome);
      failure.requestDispatched = error.requestDispatched;
      throw failure;
    }
  }


  // Both restore routes return import_archive's decided result. Maintenance
  // failures mean the restore succeeded but services need operator attention.
  function validBackupRestoreResult(result) {
    const strings = (value) => Array.isArray(value) && value.every(isNonEmptyString);
    return Boolean(result && result.ok === true
      && Array.isArray(result.systems)
      && result.systems.every((system) => system && isNonEmptyString(system.id) && typeof system.label === "string")
      && (result.default_system_id === null || typeof result.default_system_id === "string")
      && strings(result.restored_paths)
      && typeof result.restored_history_database === "boolean"
      && strings(result.stopped_containers) && strings(result.restarted_containers)
      && result.restart_failures && typeof result.restart_failures === "object"
      && !Array.isArray(result.restart_failures)
      && Object.entries(result.restart_failures).every(([key, value]) => isNonEmptyString(key) && typeof value === "string"));
  }

  async function fetchBackupRestore(url, options) {
    try {
      const payload = await fetchJson(url, options);
      requireMutationResult(validBackupRestoreResult(payload), "backup restore");
      const kept = Array.isArray(payload.set_aside_history_files) ? payload.set_aside_history_files.filter(Boolean) : [];
      const detail = [kept.length && `Set aside damaged history files: ${kept.join(", ")}.`, payload.history_follow_up, payload.key_notice].filter(Boolean).map((note) => ` ${note}`).join("");
      return { ...payload, restoreDetail: detail };
    } catch (error) {
      // An ok:false 2xx is not the route's documented pre-apply refusal.
      if ((error.status >= 200 && error.status < 300)
          || (error.name === "AbortError" && error.requestDispatched)) {
        error.adminOutcome = "unknown";
        error.outcomeUnknown = true;
      }
      throw error;
    }
  }

  function describeBackupRestoreFailure(error, source = "") {
    if (error?.outcomeUnknown) {
      return `It is unknown whether the restore${source ? ` from ${source}` : ""} finished. ${error.message} Refresh the page to check the current settings before restoring again. Check the backup again for a new inspection receipt.`;
    }
    return `Import failed: ${error.message || error}`;
  }

  const DEFAULT_REQUEST_TIMEOUT_MS = 60000;
  // The longest copy to an ESXi host; esxi_host_prep.py stops it after the same time.
  const ESXI_TRANSFER_TIMEOUT_MS = 15 * 60 * 1000;
  // Backup and debug downloads and restore uploads move whole archives and may
  // stop and restart containers, so they get a long limit instead of 60 s.
  const BACKUP_TRANSFER_TIMEOUT_MS = 30 * 60 * 1000;
  // Orphaned-history scans and purges walk every history row and segment and
  // can take minutes on large history, so they get the same long limit.
  const HISTORY_MAINTENANCE_TIMEOUT_MS = 30 * 60 * 1000;

  function requestTimeoutError(timeoutMs) {
    const seconds = Math.max(1, Math.round(timeoutMs / 1000));
    const length = seconds >= 120
      ? `${Math.round(seconds / 60)} minutes`
      : `${seconds} second${seconds === 1 ? "" : "s"}`;
    const error = new Error(`Timed out after ${length}. Check that the host is reachable and try again.`);
    error.name = "TimeoutError";
    error.timedOut = true;
    return error;
  }

  async function fetchWithTimeout(url, options = {}) {
    // Every ordinary request gives up after timeoutMs so a stalled SSH or API hop
    // cannot leave a panel on "Inspecting..." forever. Callers may pass their own
    // signal (runtime actions do) and still get the timeout on top of it.
    // With readBody the timer also covers reading the body (fetch resolves once
    // headers arrive), and the call resolves to { response, body }.
    const { timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS, signal: callerSignal, readBody, ...fetchOptions } = options;
    const controller = new AbortController();
    let dispatched = false;
    let rejectStopped;
    const stopped = new Promise((_resolve, reject) => { rejectStopped = reject; });
    const stop = (error) => {
      if (controller.signal.aborted) return;
      // Reject first: a body reader may translate its abort into a protocol error.
      rejectStopped(error);
      controller.abort(error);
    };
    const cancel = () => {
      const error = new Error("The operation was aborted.");
      error.name = "AbortError";
      stop(error);
    };
    const timerId = setTimeout(() => stop(requestTimeoutError(timeoutMs)),
      Math.max(1, Number(timeoutMs) || DEFAULT_REQUEST_TIMEOUT_MS));
    if (callerSignal?.aborted) cancel();
    else callerSignal?.addEventListener("abort", cancel, { once: true });
    try {
      // Race the complete reader, not only fetch or the abort signal. Synthetic
      // readers and broken transports may ignore abort indefinitely.
      const operation = (async () => {
        if (controller.signal.aborted) throw controller.signal.reason;
        dispatched = true;
        const response = await fetch(url, { ...fetchOptions, signal: controller.signal });
        if (controller.signal.aborted) throw controller.signal.reason;
        const body = readBody ? await readBody(response, controller.signal) : null;
        if (controller.signal.aborted) throw controller.signal.reason;
        return readBody ? { response, body } : response;
      })();
      return await Promise.race([stopped, operation]);
    } catch (error) {
      error.requestDispatched = dispatched;
      throw error;
    } finally {
      clearTimeout(timerId);
      callerSignal?.removeEventListener("abort", cancel);
    }
  }

  // Export responses: the archive on success, the JSON error body otherwise.
  function readDownloadOrError(response) {
    return response.ok ? response.blob() : readJsonResponse(response);
  }

  function readOptionalSecretValue(field) {
    const value = field?.value;
    return value === undefined || value === null || value === "" ? null : value;
  }

  function encodeUtf8Base64(value) {
    const text = String(value ?? "");
    const bytes = new TextEncoder().encode(text);
    let binary = "";
    bytes.forEach((byte) => {
      binary += String.fromCharCode(byte);
    });
    return window.btoa(binary);
  }

  function resolveDownloadFilename(response, fallbackName) {
    const contentDisposition = response.headers.get("Content-Disposition") || "";
    const match = contentDisposition.match(/filename="([^"]+)"/i);
    return match ? match[1] : fallbackName;
  }

  function collectTlsTargetHost() {
    return elements.setupTruenasHost?.value?.trim() || "";
  }

  function readTextFile(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.onerror = () => reject(reader.error || new Error("Unable to read the selected PEM file."));
      reader.readAsText(file);
    });
  }

  async function uploadEsxiHostPrepPackage() {
    if (!platformSupportsEsxiHostPrep()) {
      setBanner("ESXi host prep is only available when the current platform is VMware ESXi.", "error");
      return;
    }
    if (!elements.setupSshEnabled?.checked) {
      setBanner("Turn on SSH first so the upload can use the ESXi SSH login.", "error");
      return;
    }
    const file = elements.setupEsxiHostPrepFile?.files?.[0] || null;
    if (!file) {
      setBanner("Choose an ESXi .zip or .vib package first.", "error");
      return;
    }
    if (elements.setupEsxiHostPrepUploadButton) {
      elements.setupEsxiHostPrepUploadButton.disabled = true;
    }
    showEsxiHostPrepOutcome(`Uploading ${file.name} into the admin host-prep temp area...`);
    try {
      const arrayBuffer = await file.arrayBuffer();
      const response = await fetchJson(
        `/api/admin/esxi-host-prep/upload?filename=${encodeURIComponent(file.name)}`,
        {
          method: "POST",
          headers: { "Content-Type": "application/octet-stream" },
          body: arrayBuffer,
          timeoutMs: BACKUP_TRANSFER_TIMEOUT_MS,
        }
      );
      state.esxiHostPrep = {
        ...(state.esxiHostPrep || {}),
        staged_packages: Array.isArray(response.packages) ? response.packages : currentStagedEsxiHostPrepPackages(),
      };
      state.selectedEsxiHostPrepToken = response.package?.token || state.selectedEsxiHostPrepToken;
      renderEsxiHostPrepPackages(state.selectedEsxiHostPrepToken);
      if (elements.setupEsxiHostPrepFile) {
        elements.setupEsxiHostPrepFile.value = "";
      }
      if (elements.setupEsxiHostPrepFileLabel) {
        elements.setupEsxiHostPrepFileLabel.textContent = response.package?.filename || file.name;
      }
      syncEsxiHostPrepFields();
      showEsxiHostPrepOutcome(`Uploaded ${response.package?.filename || file.name}.`, "success");
    } catch (error) {
      showEsxiHostPrepOutcome(`ESXi package upload failed: ${error.message || error}`, "error");
    } finally {
      if (elements.setupEsxiHostPrepUploadButton) {
        elements.setupEsxiHostPrepUploadButton.disabled = Boolean(state.sessionStopped);
      }
    }
  }

  async function installEsxiHostPrepPackage() {
    let payload;
    try {
      payload = collectEsxiHostPrepInstallPayload();
    } catch (error) {
      showEsxiHostPrepOutcome(error.message || String(error), "error");
      return;
    }
    const filename = getSelectedEsxiHostPrepPackage()?.filename || "the staged package";
    if (elements.setupEsxiHostPrepInstallButton) {
      elements.setupEsxiHostPrepInstallButton.disabled = true;
    }
    showEsxiHostPrepOutcome(`Uploading ${filename} to ${payload.host} and running the ESXi install command...`);
    try {
      const result = await fetchJson("/api/admin/esxi-host-prep/install", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        // Longer than every step on the host together (connect, clear, copy, install, verify, clean up).
        timeoutMs: ESXI_TRANSFER_TIMEOUT_MS + 8 * payload.timeout_seconds * 1000,
      });
      state.esxiHostPrep = {
        ...(state.esxiHostPrep || {}),
        staged_packages: Array.isArray(result.packages) ? result.packages : currentStagedEsxiHostPrepPackages(),
      };
      const detail = result.detail || "ESXi host prep finished.";
      showEsxiHostPrepOutcome(
        `${payload.host}: ${detail} ${describeEsxiHostPrepInstall(result)}`.trim(), result.install_ok ? "success" : "error", detail,
      );
    } catch (error) {
      try {
        await refreshState({ quiet: true });
      } catch {
        // Keep the install error primary when the follow-up state refresh also fails.
      }
      const unknown = `It is unknown whether ${filename} was installed on ${payload.host}. `
        + `${error.timedOut ? "Admin did not answer in time." : error.message} `
        + "Check the installed software on the host before you install it again.";
      showEsxiHostPrepOutcome(
        error.outcomeUnknown ? unknown : `ESXi host prep failed: ${error.message || error}`, "error",
      );
    } finally {
      syncEsxiHostPrepFields();
    }
  }

  function captureTlsEditorOperation(name, host) {
    // The TLS target is the HTTPS host plus the optional certificate name. The
    // editor owner already covers visits, draft edits and the host field; the
    // server name is checked here because it is not part of that target.
    const operation = captureAdminEditorOperation(name);
    const sequence = state.adminEditorOperationSeq[name];
    const serverName = collectTlsServerName();
    const sameTarget = () => operation.sameTarget() && collectTlsTargetHost() === host
      && collectTlsServerName() === serverName;
    const owns = () => operation.owns() && sameTarget();
    // This request's button is released by whichever request of this kind is
    // newest. Not every draft change (storage-view delete, duplicate or order
    // reset) releases editor controls, so a retired request still releases its
    // button unless a newer request of the same kind now holds it.
    const latest = () => state.adminEditorOperationSeq[name] === sequence;
    return {
      owns,
      sameEditor: operation.sameEditor,
      sameTarget,
      latest,
      serverName,
      advance: operation.advance,
    };
  }

  async function inspectTlsCertificate() {
    const host = collectTlsTargetHost();
    if (!host) {
      setBanner("Enter the HTTPS host first.", "error");
      return;
    }
    const owner = captureTlsEditorOperation("tls-inspect", host);
    if (elements.setupInspectTlsButton) {
      elements.setupInspectTlsButton.disabled = true;
    }
    if (elements.setupTlsInspectionResult) {
      elements.setupTlsInspectionResult.textContent = `Inspecting the presented TLS certificate details for ${host}...`;
    }
    try {
      const payload = await fetchJson("/api/admin/tls/inspect", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          host,
          timeout_seconds: 10,
          tls_server_name: owner.serverName || null,
        }),
      });
      // #737: a late answer for an earlier editor or target is dropped.
      if (!owner.owns()) return;
      state.tlsInspection = payload.inspection || null;
      renderTlsInspection();
      syncVerifySslHelp();
      syncTlsServerNameHelp();
      renderTlsServerNameSuggestions();
      const validityWarning = tlsLeafValidityWarning(payload.inspection?.leaf);
      if (elements.setupTlsInspectionResult) {
        elements.setupTlsInspectionResult.textContent = validityWarning
          ? `Inspected ${payload.inspection?.host || host}. ${validityWarning}`
          : `Inspected ${payload.inspection?.host || host}. Compare the fingerprints before trusting or importing anything.`;
      }
      setBanner(
        validityWarning
          ? `Fetched the TLS certificate for ${payload.inspection?.host || host}. ${validityWarning}`
          : `Fetched the presented TLS certificate details for ${payload.inspection?.host || host}.`,
        validityWarning ? "error" : "success"
      );
    } catch (error) {
      if (!owner.owns()) return;
      if (elements.setupTlsInspectionResult) {
        elements.setupTlsInspectionResult.textContent = `TLS inspection failed: ${error.message || error}`;
      }
      setBanner(`TLS inspection failed: ${error.message || error}`, "error");
    } finally {
      // A newer inspection holds the button; otherwise release it, even when
      // this answer was dropped as stale (#737 review).
      if (owner.latest() && elements.setupInspectTlsButton) {
        elements.setupInspectTlsButton.disabled = Boolean(state.sessionStopped);
      }
    }
  }

  async function trustRemoteTlsCertificate(mode = "replace") {
    const addMode = mode === "add";
    const host = collectTlsTargetHost();
    if (!host) {
      setBanner("Enter the HTTPS host first.", "error");
      return;
    }
    const existingPath = addMode ? elements.setupTlsCaBundlePath?.value?.trim() || null : null;
    const owner = captureTlsEditorOperation("tls-trust-remote", host);
    if (elements.setupTrustRemoteTlsButton) {
      elements.setupTrustRemoteTlsButton.disabled = true;
    }
    if (elements.setupAddPinnedTlsButton) {
      elements.setupAddPinnedTlsButton.disabled = true;
    }
    if (elements.setupTlsImportResult) {
      elements.setupTlsImportResult.textContent = `Saving the presented remote certificate material for ${host}...`;
    }
    try {
      const payload = await fetchJson("/api/admin/tls/trust-remote", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          host,
          timeout_seconds: 10,
          system_id: elements.setupSystemId?.value?.trim() || null,
          bundle_name: suggestedTlsBundleName(),
          ...(state.tlsInspection?.leaf?.sha256_fingerprint ? { expected_fingerprint: state.tlsInspection.leaf.sha256_fingerprint } : {}),
          ...(addMode ? { mode: "add", existing_bundle_path: existingPath } : {}),
          tls_server_name: owner.serverName || null,
        }),
      });
      // #737: never put another editor's or target's bundle path or
      // verify-SSL state into the form that is open now.
      if (!owner.owns()) return;
      const draftBefore = setupDraftSnapshot();
      if (payload.tls_pin_leaf && !payload.validation?.validated) {
        throw new Error(buildTlsValidationSuggestion(payload.validation) || "The certificate could not be verified.");
      }
      if (payload.tls_pin_leaf === true) {
        state.trustedLeafPath = payload.bundle_path;
      }
      state.tlsInspection = payload.inspection || state.tlsInspection;
      if (elements.setupTlsCaBundlePath) {
        elements.setupTlsCaBundlePath.value = payload.bundle_path || "";
      }
      // #954: only turn certificate checks on for a bundle that just passed.
      const validated = Boolean(payload.validation?.validated);
      if (elements.setupVerifySsl && validated) {
        elements.setupVerifySsl.checked = true;
      }
      const leftOff = !validated && !elements.setupVerifySsl?.checked;
      recordSetupDraftChange(draftBefore);
      owner.advance();
      renderTlsInspection();
      syncVerifySslHelp();
      syncTlsServerNameHelp();
      renderTlsServerNameSuggestions();
      syncApiSecretReentry();
      const reentry = String(elements.setupApiSecretReentryNote?.textContent || "");
      const trusted = syncTlsTrustStatus(payload.validation || null);
      const validationDetail = buildTlsValidationSuggestion(payload.validation);
      if (elements.setupTlsImportResult) {
        elements.setupTlsImportResult.textContent = trusted
          ? (addMode
            ? (payload.added === false
              ? `This server certificate is already in the pin file (${payload.certificate_count} pinned). Save changes to keep any other edits.`
              : `Added this server certificate to the pin file (${payload.certificate_count} of 4 pinned). Compare its SHA-256 fingerprint on the box itself before saving. ${reentry}`.trim())
            : `Verified the server certificate for ${payload.validation?.host || host}. Compare its SHA-256 fingerprint on the box itself before saving. ${reentry}`.trim())
          : `Saved the presented remote certificate material to ${payload.bundle_path}, but the validation check still needs attention. ${validationDetail || ""}${leftOff ? " Certificate checks were left off." : " Certificate checks are still on, so refreshes will fail until this passes."}`.trim();
      }
      setBanner(
        trusted
          ? `Saved and verified the presented remote certificate material for ${host}.`
          : `Saved the presented remote certificate material for ${host}, but it has not validated cleanly yet.`
      , trusted ? "success" : "info");
    } catch (error) {
      if (!owner.owns()) return;
      syncTlsTrustStatus();
      if (elements.setupTlsImportResult) {
        elements.setupTlsImportResult.textContent = `Saving the remote certificate material failed: ${error.message || error}`;
      }
      setBanner(`Saving the remote certificate material failed: ${error.message || error}`, "error");
    } finally {
      if (owner.latest()) {
        if (elements.setupTrustRemoteTlsButton) {
          elements.setupTrustRemoteTlsButton.disabled = Boolean(state.sessionStopped);
        }
        if (elements.setupAddPinnedTlsButton) {
          elements.setupAddPinnedTlsButton.disabled = Boolean(state.sessionStopped);
        }
      }
    }
  }

  async function importTlsBundle() {
    const file = elements.setupTlsCaFile?.files?.[0] || null;
    if (!file) {
      setBanner("Choose a PEM bundle before importing it into the local trust store.", "error");
      return;
    }
    const requestTarget = {
      host: collectTlsTargetHost() || null,
      system_id: elements.setupSystemId?.value?.trim() || null,
      bundle_name: suggestedTlsBundleName(),
      tls_server_name: collectTlsServerName() || null,
    };
    const owner = captureTlsEditorOperation("tls-import", requestTarget.host || "");
    const fileName = file.name || "the selected file";
    const importFor = requestTarget.system_id
      || elements.setupSystemLabel?.value?.trim()
      || "the previous system";
    const reportRetiredImport = (outcome) => {
      if (!owner.latest()) return;
      const sameEditor = owner.sameEditor();
      const messages = {
        "not-sent": {
          same: "A certificate import stopped after this form changed, so no request was sent. Import the file again to use it.",
          changed: `Certificate import for ${importFor} stopped before it was sent because the editor changed. Open ${importFor} and import the file again to use it.`,
        },
        finished: {
          same: "A certificate import finished after this form changed, so its result was not applied. Import the file again to use it.",
          changed: `Certificate import for ${importFor} finished after the editor changed, so its result was not applied. Open ${importFor} and import the file again to use it.`,
        },
        unknown: {
          same: "A certificate import returned an error after this form changed, so the result is unknown for this form. Import the file again to be sure.",
          changed: `Certificate import for ${importFor} returned an error after the editor changed, so the result is unknown. Open ${importFor} and import the file again to be sure.`,
        },
      };
      const message = sameEditor ? messages[outcome].same : messages[outcome].changed;
      if (sameEditor && elements.setupTlsImportResult) {
        elements.setupTlsImportResult.textContent = message;
      }
      setBanner(message, "info");
    };
    let requestSent = false;
    if (elements.setupTlsImportCaButton) {
      elements.setupTlsImportCaButton.disabled = true;
    }
    if (elements.setupTlsImportResult) {
      elements.setupTlsImportResult.textContent = `Importing ${fileName} into the local TLS trust store...`;
    }
    try {
      const pemText = await readTextFile(file);
      // The file read is asynchronous too. Retire it before dispatch so an old
      // editor cannot retarget the request to fields that are open now.
      if (!owner.owns()) {
        reportRetiredImport("not-sent");
        return;
      }
      requestSent = true;
      const payload = await fetchJson("/api/admin/tls/import", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          pem_text: pemText,
          ...requestTarget,
        }),
      });
      if (!owner.owns()) {
        reportRetiredImport("finished");
        return;
      }
      const draftBefore = setupDraftSnapshot();
      state.trustedLeafPath = null;
      if (elements.setupTlsCaBundlePath) {
        elements.setupTlsCaBundlePath.value = payload.bundle_path || "";
      }
      // #954: only turn certificate checks on for a bundle that just passed.
      const validated = Boolean(payload.validation?.validated);
      if (elements.setupVerifySsl && validated) {
        elements.setupVerifySsl.checked = true;
      }
      const leftOff = !validated && !elements.setupVerifySsl?.checked;
      recordSetupDraftChange(draftBefore);
      owner.advance();
      syncVerifySslHelp();
      syncApiSecretReentry();
      const trusted = syncTlsTrustStatus(payload.validation || null);
      const validationDetail = buildTlsValidationSuggestion(payload.validation);
      if (elements.setupTlsImportResult) {
        elements.setupTlsImportResult.textContent = trusted
          ? `Imported ${payload.certificate_count} certificate${payload.certificate_count === 1 ? "" : "s"} into ${payload.bundle_path} and verified it for ${payload.validation?.host || requestTarget.host || "this host"}.`
          : `Imported ${payload.certificate_count} certificate${payload.certificate_count === 1 ? "" : "s"} into ${payload.bundle_path}. ${validationDetail || defaultTlsTrustDetail({ bundlePath: payload.bundle_path })}${leftOff ? " Certificate checks were left off." : " Certificate checks are still on, so refreshes will fail until this passes."}`.trim();
      }
      setBanner(
        trusted
          ? `Imported and verified PEM trust bundle from ${fileName}.`
          : `Imported PEM trust bundle from ${fileName}.`
      , trusted ? "success" : "info");
    } catch (error) {
      if (!owner.owns()) {
        reportRetiredImport(requestSent ? "unknown" : "not-sent");
        return;
      }
      syncTlsTrustStatus();
      if (elements.setupTlsImportResult) {
        elements.setupTlsImportResult.textContent = `TLS bundle import failed: ${error.message || error}`;
      }
      setBanner(`TLS bundle import failed: ${error.message || error}`, "error");
    } finally {
      if (owner.latest() && elements.setupTlsImportCaButton) {
        elements.setupTlsImportCaButton.disabled = Boolean(state.sessionStopped);
      }
    }
  }

  function refreshState({ quiet = false, canPublish = null, failureMessage = null, catalogOnly = false, catalogOwner = null } = {}) {
    // Capture notification ownership now, even if this read must queue. A quiet
    // post-write refresh still runs after its dialog closes, but cannot borrow
    // a successor's banner or editor intent when it eventually completes.
    const admitted = !canPublish || canPublish();
    if (admitted) state.bannerRevision = (state.bannerRevision || 0) + 1;
    const options = { quiet, canPublish, failureMessage, catalogOnly, catalogOwner,
      bannerRevision: state.bannerRevision,
      editorGeneration: state.setupEditorGeneration,
      draftRevision: state.setupDraftRevision,
      storageViewId: state.selectedStorageViewId };
    if (state.refreshPromise) {
      // A refresh is already running. Instead of silently returning (which left callers
      // that awaited refreshState() after a save reading stale lists), queue exactly one
      // follow-up refresh that starts once the in-flight one settles, and hand every
      // caller that promise so their post-refresh lookups observe state at least as new
      // as their own write.
      // A closed restore still requires the read, but cannot retire a live
      // queued caller's notification. All callers await the same fresh read.
      if (!state.refreshQueued || admitted) state.refreshQueuedOptions = options;
      if (!state.refreshQueued) {
        state.refreshQueued = state.refreshPromise
          .catch(() => {})
          .then(() => startRefreshState(state.refreshQueuedOptions));
      }
      return state.refreshQueued;
    }
    return startRefreshState(options);
  }

  function startRefreshState(options = {}) {
    state.refreshQueued = null;
    state.refreshQueuedOptions = null;
    const run = runRefreshState(options).finally(() => {
      if (state.refreshPromise === run) {
        state.refreshPromise = null;
      }
    });
    state.refreshPromise = run;
    return run;
  }

  async function runRefreshState({ quiet = false, canPublish = null, failureMessage = null,
    bannerRevision = state.bannerRevision, editorGeneration = state.setupEditorGeneration,
    draftRevision = state.setupDraftRevision, storageViewId = state.selectedStorageViewId, catalogOnly = false, catalogOwner = null } = {}) {
    const ownsBanner = () => (!canPublish || canPublish()) && state.bannerRevision === bannerRevision
      && state.setupEditorGeneration === editorGeneration && state.setupDraftRevision === draftRevision
      && state.selectedStorageViewId === storageViewId;
    if (elements.refreshStateButton) {
      elements.refreshStateButton.disabled = true;
    }
    if (!quiet && ownsBanner()) {
      setBanner("Refreshing...");
      bannerRevision = state.bannerRevision;
    }
    try {
      const payload = await fetchJson("/api/admin/state");
      if (!Array.isArray(payload.systems) || !Array.isArray(payload.profiles)) {
        throw new Error("Invalid admin state response. Last known state retained; retry the refresh.");
      }
      state.admin = payload.admin || {};
      state.appVersion = payload.app_version || state.appVersion;
      state.releaseStatus = payload.release_status || state.releaseStatus;
      state.systems = Array.isArray(payload.systems) ? payload.systems : [];
      state.defaultSystemId = payload.default_system_id || null;
      state.profiles = Array.isArray(payload.profiles) ? payload.profiles : [];
      state.siteFirstBay = Number(payload.layout_slot_number_base) || 0;
      state.configurationWarnings = Array.isArray(payload.configuration_warnings) ? payload.configuration_warnings : [];
      state.storageViewTemplates = Array.isArray(payload.storage_view_templates) ? payload.storage_view_templates : [];
      state.platformDefaults = payload.setup_platform_defaults || {};
      state.sshKeys = Array.isArray(payload.ssh_keys) ? payload.ssh_keys : [];
      state.sshKeyWarnings = payload.ssh_key_warnings || [];
      state.esxiHostPrep = payload.esxi_host_prep || state.esxiHostPrep;
      if (
        !currentStagedEsxiHostPrepPackages().some((item) => item.token === state.selectedEsxiHostPrepToken)
      ) {
        state.selectedEsxiHostPrepToken = currentStagedEsxiHostPrepPackages()[0]?.token || "";
      }
      state.runtime = payload.runtime || { available: false, detail: null, containers: [] };
      state.runtimeBehavior = payload.runtime_behavior || state.runtimeBehavior;
      state.backupDefaults = payload.backup_defaults || state.backupDefaults;
      if (!state.selectedBackupPaths.length && Array.isArray(state.backupDefaults?.included_paths)) {
        state.selectedBackupPaths = [...state.backupDefaults.included_paths];
      }
      if (!state.selectedDebugPaths.length && Array.isArray(state.backupDefaults?.debug_included_paths)) {
        state.selectedDebugPaths = [...state.backupDefaults.debug_included_paths];
      }
      // Paint the fresh admin state first; the removed-system history scan hits SQLite
      // and must not hold up container status or the saved-system lists.
      if (catalogOnly) {
        // Current catalog admission owns pin validity, even if its initiating
        // mutation retired. Preserve only a still-current mutation across this
        // synchronous delta; never advance an owner that retired during the GET.
        const ownsCatalogDraft = catalogOwner?.owns() === true;
        const draftBefore = setupDraftSnapshot();
        renderProfileSetupDependencies();
        recordSetupDraftChange(draftBefore);
        if (ownsCatalogDraft) catalogOwner.advance();
        renderExistingSystemCatalog();
        renderRuntimeCards();
      } else {
        renderAll();
      }
      if (!catalogOnly && state.loadedSystemId) {
        void fetchLiveEnclosures({ quiet: true });
        void fetchStorageViewCandidates({ quiet: true });
      }
      // The scan can take minutes on large history; the history section shows its
      // own progress, so the refresh reports done without waiting on it.
      void loadOrphanedHistory({ quiet: true });
      if (!quiet && ownsBanner()) {
        setBanner("Refreshed.", "success");
      }
      return true;
    } catch (error) {
      if (ownsBanner()) {
        setBanner(failureMessage || `Unable to refresh admin state: ${error.message || error}`, "error");
      }
      return false;
    } finally {
      if (elements.refreshStateButton) {
        elements.refreshStateButton.disabled = Boolean(state.sessionStopped);
      }
    }
  }

  function runtimeContainerObservation(payload, containerKey) {
    const runtime = payload?.runtime || payload || {};
    const containers = Array.isArray(runtime.containers) ? runtime.containers : [];
    return {
      runtime,
      runtimeAvailable: runtime.available === true,
      container: containers.find((item) => String(item?.key || "") === String(containerKey || "")) || null,
    };
  }

  function runtimeActionHasConverged(observation, action) {
    const container = observation?.container;
    if (!observation?.runtimeAvailable || !container || typeof container.running !== "boolean") {
      return false;
    }
    if (action === "stop") {
      return container.running === false;
    }
    const health = String(container.health || "").trim().toLowerCase();
    const healthReady = !health || health === "healthy" || health === "unavailable";
    return container.running === true && healthReady;
  }

  function describeRuntimeObservation(observation) {
    const container = observation?.container;
    if (!observation?.runtimeAvailable) {
      return `container control unavailable${observation?.runtime?.detail ? ` (${observation.runtime.detail})` : ""}`;
    }
    if (!container) {
      return "container not found";
    }
    const health = String(container.health || "").trim() || "unavailable";
    const statusText = String(container.status_text || container.status || "unknown").trim();
    return `running=${String(container.running)}, health=${health}, status=${statusText}`;
  }

  function setRuntimeContainerPending(containerKey, pending) {
    const buttons = elements.runtimeCards?.querySelectorAll("[data-runtime-action][data-container-key]") || [];
    buttons.forEach((button) => {
      if (String(button.dataset.containerKey || "") === String(containerKey || "")) {
        button.disabled = Boolean(pending || state.sessionStopped);
      }
    });
  }

  function sleepForRuntimePoll(delayMs, signal) {
    if (signal?.aborted) {
      return Promise.reject(new DOMException("Stopped waiting for the container.", "AbortError"));
    }
    return new Promise((resolve, reject) => {
      const cleanup = () => signal?.removeEventListener("abort", cancelDelay);
      const finishDelay = () => {
        cleanup();
        resolve();
      };
      const timerId = setTimeout(finishDelay, Math.max(0, Number(delayMs) || 0));
      const cancelDelay = () => {
        clearTimeout(timerId);
        cleanup();
        reject(new DOMException("Stopped waiting for the container.", "AbortError"));
      };
      signal?.addEventListener("abort", cancelDelay, { once: true });
    });
  }

  async function waitForRuntimeConvergence(containerKey, action, options = {}) {
    const maxAttempts = Math.max(1, Number(options.maxAttempts) || 20);
    const pollIntervalMs = Math.max(0, Number(options.pollIntervalMs) || 1000);
    const pollTimeoutMs = Math.max(1, Number(options.pollTimeoutMs) || 5000);
    const signal = options.signal;
    const sleep = options.sleep || sleepForRuntimePoll;
    let lastObservation = null;
    let lastPollError = "";

    for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
      if (attempt > 0) {
        await sleep(pollIntervalMs, signal);
      }
      if (signal?.aborted) {
        throw new DOMException("Stopped waiting for the container.", "AbortError");
      }
      const pollController = new AbortController();
      let pollTimedOut = false;
      const cancelPoll = () => pollController.abort();
      signal?.addEventListener("abort", cancelPoll, { once: true });
      const pollTimerId = setTimeout(() => {
        pollTimedOut = true;
        pollController.abort();
      }, pollTimeoutMs);
      try {
        const payload = await fetchJson("/api/admin/runtime", { signal: pollController.signal });
        lastObservation = runtimeContainerObservation(payload, containerKey);
        lastPollError = "";
        state.runtime = lastObservation.runtime;
        renderRuntimeCards();
        if (runtimeActionHasConverged(lastObservation, action)) {
          return lastObservation;
        }
      } catch (error) {
        if (signal?.aborted) {
          throw new DOMException("Stopped waiting for the container.", "AbortError");
        }
        if (pollTimedOut && error?.name === "AbortError") {
          lastPollError = `Status request timed out after ${pollTimeoutMs} ms`;
        } else {
          lastPollError = String(error?.message || error);
        }
      } finally {
        clearTimeout(pollTimerId);
        signal?.removeEventListener("abort", cancelPoll);
      }
    }

    const lastState = describeRuntimeObservation(lastObservation);
    const pollError = lastPollError ? ` Last check failed: ${lastPollError}.` : "";
    const verb = action === "stop" ? "stop" : action === "restart" ? "restart" : "start";
    const containers = Array.isArray(state.runtime?.containers) ? state.runtime.containers : [];
    const label = containers.find((container) => container?.key === containerKey)?.label || containerKey;
    throw new Error(
      `Timed out waiting for ${label} to ${verb} (still: ${lastState}).${pollError} Check \`docker compose ps\` or try again.`
    );
  }

  async function executeRuntimeAction(containerKey, action, options = {}) {
    const verb =
      action === "stop"
        ? "Stopping"
        : action === "restart"
          ? "Restarting"
          : "Starting";
    const actionTimeoutMs = Math.max(1, Number(options.actionTimeoutMs) || 35000);
    const signal = options.signal;
    const containers = Array.isArray(state.runtime?.containers) ? state.runtime.containers : [];
    const label = containers.find((container) => container?.key === containerKey)?.label || containerKey;
    setBanner(`${verb} ${label}...`);
    try {
      if (signal?.aborted) {
        throw new DOMException("Container action cancelled.", "AbortError");
      }
      const actionController = new AbortController();
      let actionTimedOut = false;
      const cancelAction = () => actionController.abort();
      signal?.addEventListener("abort", cancelAction, { once: true });
      const actionTimerId = setTimeout(() => {
        actionTimedOut = true;
        actionController.abort();
      }, actionTimeoutMs);
      let payload;
      try {
        payload = await fetchJson(`/api/admin/runtime/containers/${encodeURIComponent(containerKey)}/${action}`, {
          method: "POST",
          signal: actionController.signal,
        });
      } catch (error) {
        if (signal?.aborted) {
          throw new DOMException("Container action cancelled.", "AbortError");
        }
        if (actionTimedOut && error?.name === "AbortError") {
          const timeoutError = new Error(
            `Action request timed out after ${actionTimeoutMs} ms; container state may have changed.`
          );
          timeoutError.runtimeActionOutcomeUnknown = true;
          throw timeoutError;
        }
        throw error;
      } finally {
        clearTimeout(actionTimerId);
        signal?.removeEventListener("abort", cancelAction);
      }
      if (payload?.runtime) {
        state.runtime = payload.runtime;
        renderRuntimeCards();
      }
      const observation = await waitForRuntimeConvergence(containerKey, action, options);
      const health = String(observation.container?.health || "").trim().toLowerCase();
      if (action === "stop") {
        setBanner(`${label} stopped.`, "success");
      } else if (health && health !== "unavailable") {
        setBanner(`${label} is running and healthy.`, "success");
      } else {
        setBanner(`${label} is running; health unavailable.`, "success");
      }
      return true;
    } catch (error) {
      const actionLabel = action === "stop" ? "Stop" : action === "restart" ? "Restart" : "Start";
      if (error?.name === "AbortError" || signal?.aborted) {
        setBanner(`${actionLabel} of ${label} was cancelled.`, "info");
      } else if (error?.runtimeActionOutcomeUnknown || error?.outcomeUnknown) {
        // Either this path's own action timeout or fetchJson's unknown
        // mutation outcome: the container state may have changed.
        setBanner(`${actionLabel} of ${label}: status unknown. ${error.message}`, "error");
      } else {
        setBanner(`${actionLabel} of ${label} failed: ${error.message || error}`, "error");
      }
      return false;
    }
  }

  function runRuntimeAction(containerKey, action, options = {}) {
    const key = String(containerKey || "");
    if (state.sessionStopped) {
      return Promise.resolve(false);
    }
    const existing = state.runtimeActionPromises.get(key);
    if (existing) {
      return existing;
    }

    const controller = new AbortController();
    state.runtimeActionControllers.set(key, controller);
    const pending = executeRuntimeAction(key, action, { ...options, signal: controller.signal })
      .finally(() => {
        if (state.runtimeActionPromises.get(key) === pending) {
          state.runtimeActionPromises.delete(key);
          state.runtimeActionControllers.delete(key);
          setRuntimeContainerPending(key, false);
        }
      });
    state.runtimeActionPromises.set(key, pending);
    setRuntimeContainerPending(key, true);
    return pending;
  }

  function cancelAllRuntimeActionPolling() {
    state.runtimeActionControllers.forEach((controller) => controller.abort());
  }

  async function confirmRuntimeAction(containerKey, action, trigger = null) {
    const key = String(containerKey || "");
    if (state.sessionStopped || state.runtimeActionPromises.has(key)) return false;
    if (action === "stop" || action === "restart") {
      const label = (Array.isArray(state.runtime?.containers) ? state.runtime.containers : []).find((c) => c?.key === key)?.label || key;
      const stopping = action === "stop";
      const verb = stopping ? "Stop" : "Restart";
      const impact = ({
        ui: `The main UI and Storage Fabric pages will be unavailable ${stopping ? "until you start Main UI again." : "briefly while Main UI restarts."}`,
        history: `Disk history recording and charts will ${stopping ? "pause until you start History again." : "be unavailable briefly while History restarts."}`,
        admin: `This Admin page will disconnect ${stopping ? "until you start Admin again from Docker." : "briefly while Admin restarts. Reload once it is back."}`,
      })[key] || `${label} will ${stopping ? "stop responding until you start it again." : "be unavailable briefly while it restarts."}`;
      if (!(await confirmActionDialog(`${verb} ${label}?`, impact, `${verb} ${label}`, trigger))) return false;
    }
    return runRuntimeAction(key, action);
  }

  function describeBackupContents(groupKeys) {
    const keys = new Set(Array.isArray(groupKeys) ? groupKeys.filter((k) => typeof k === "string" && k) : []);
    const items = [];
    if (keys.has("config_file") || keys.has("runtime_overrides_file")) items.push("settings");
    else {
      if (keys.has("profile_file")) items.push("layouts");
      if (keys.has("mapping_file")) items.push("bay assignments");
      if (keys.has("sas_fabric_alias_file")) items.push("Storage Fabric names");
      if (keys.has("slot_detail_file")) items.push("bay cache");
    }
    if (keys.has("history_db")) items.push("History");
    if (keys.has("ssh_keys")) items.push("SSH keys");
    if (keys.has("tls_trust")) items.push("TLS certificates");
    if (keys.has("known_hosts")) items.push("known hosts");
    return items.length <= 1 ? items.join("") : `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}`;
  }

  function importedBackupGroupKeys(payload) {
    const absent = new Set(Array.isArray(payload?.preserved_absent_groups) ? payload.preserved_absent_groups : []);
    const keys = (Array.isArray(payload?.included_groups) ? payload.included_groups : [])
      .filter((k) => typeof k === "string" && k && !absent.has(k) && (k !== "history_db" || payload?.restored_history_database !== false));
    if (payload?.restored_history_database === true && !keys.includes("history_db")) keys.push("history_db");
    return keys;
  }

  function runBackupOperation(key, operation) {
    state.operationPromises ||= {};
    if (state.operationPromises[key]) return state.operationPromises[key];
    const pending = Promise.resolve().then(operation).finally(() => {
      delete state.operationPromises[key];
      syncBackupControls();
    });
    state.operationPromises[key] = pending;
    syncBackupControls();
    return pending;
  }

  function exportBackup() {
    return runBackupOperation("exportBackup", runExportBackup);
  }

  async function runExportBackup() {
    const encrypt = Boolean(elements.backupEncryptToggle?.checked);
    const passphrase = readOptionalSecretValue(elements.backupExportPassphrase);
    const packaging = elements.backupPackaging?.value || "tar.zst";
    const policy = getBackupExportPolicy();
    if (!policy.allowed) {
      setBanner(policy.guidance, "error");
      syncBackupControls();
      return;
    }
    if (elements.backupExportButton) {
      elements.backupExportButton.disabled = true;
    }
    if (elements.backupExportResult) {
      elements.backupExportResult.textContent = "Preparing backup bundle...";
    }
    try {
      const stopServices = state.runtime?.available === true && state.runtime.mode !== "kubernetes" && !state.admin?.config_managed
        && Boolean(elements.backupExportStopToggle?.checked);
      const restartServices = stopServices && Boolean(elements.backupExportRestartToggle?.checked);
      const { response, body: download } = await fetchWithTimeout(
        `/api/admin/backup/export?stop_services=${String(stopServices)}&restart_services=${String(restartServices)}`,
        {
          timeoutMs: BACKUP_TRANSFER_TIMEOUT_MS,
          readBody: readDownloadOrError,
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            encrypt,
            passphrase,
            packaging,
            included_paths: state.selectedBackupPaths,
          }),
        }
      );
      if (!response.ok) {
        throw new Error(describeApiError(download?.detail) || `Request failed with ${response.status}`);
      }
      const blob = download;
      const objectUrl = window.URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = objectUrl;
      const actualPackaging = response.headers.get("X-Backup-Packaging") || packaging;
      anchor.download = resolveDownloadFilename(
        response,
        `jbod-system-backup${actualPackaging === "tar.zst" ? ".tar.zst" : actualPackaging === "tar.gz" ? ".tar.gz" : `.${actualPackaging}`}`
      );
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      window.URL.revokeObjectURL(objectUrl);
      const outcome = describeMaintenanceOutcome({
        stopped: response.headers.get("X-Admin-Stopped-Containers"),
        restarted: response.headers.get("X-Admin-Restarted-Containers"),
        failures: response.headers.get("X-Admin-Restart-Failures"),
      });
      const exportedGroups = String(response.headers.get("X-Backup-Included-Groups") || "").split(",").map((s) => s.trim()).filter(Boolean);
      const contents = describeBackupContents(exportedGroups);
      const what = contents ? ` (${contents})` : "";
      renderMaintenanceResult(elements.backupExportResult, `Backup saved as ${actualPackaging}${what}`, outcome);
      if (outcome.ok) {
        setBanner(`Backup exported as ${actualPackaging}${what}.`, "success");
      } else {
        setBanner(`Backup exported as ${actualPackaging}${what}, but ${outcome.sentence} Use the Start button in the export result.`, "error");
      }
      await refreshState({ quiet: true });
    } catch (error) {
      if (elements.backupExportResult) {
        elements.backupExportResult.textContent = `Export failed: ${error.message || error}`;
      }
      setBanner(`Backup export failed: ${error.message || error}`, "error");
    } finally {
      syncBackupControls();
    }
  }

  function exportDebugBundle() {
    return runBackupOperation("exportDebugBundle", runExportDebugBundle);
  }

  async function runExportDebugBundle() {
    const encrypt = Boolean(elements.debugEncryptToggle?.checked);
    const passphrase = readOptionalSecretValue(elements.debugExportPassphrase);
    const packaging = elements.debugPackaging?.value || "tar.zst";
    const scrubSecrets = Boolean(elements.debugScrubSecretsToggle?.checked);
    const scrubDiskIdentifiers = Boolean(elements.debugScrubIdentifiersToggle?.checked);
    const policy = getDebugExportPolicy();
    if (!policy.allowed) {
      setBanner(policy.guidance, "error");
      syncBackupControls();
      return;
    }
    if (elements.debugExportButton) {
      elements.debugExportButton.disabled = true;
    }
    if (elements.debugExportResult) {
      elements.debugExportResult.textContent = "Preparing debug bundle...";
    }
    try {
      const stopServices = state.runtime?.available === true && state.runtime.mode !== "kubernetes" && !state.admin?.config_managed
        && Boolean(elements.debugExportStopToggle?.checked);
      const restartServices = stopServices && Boolean(elements.debugExportRestartToggle?.checked);
      const { response, body: download } = await fetchWithTimeout(
        `/api/admin/debug/export?stop_services=${String(stopServices)}&restart_services=${String(restartServices)}`,
        {
          timeoutMs: BACKUP_TRANSFER_TIMEOUT_MS,
          readBody: readDownloadOrError,
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            encrypt,
            passphrase,
            packaging,
            included_paths: state.selectedDebugPaths,
            scrub_secrets: scrubSecrets,
            scrub_disk_identifiers: scrubDiskIdentifiers,
          }),
        }
      );
      if (!response.ok) {
        throw new Error(describeApiError(download?.detail) || `Request failed with ${response.status}`);
      }
      const blob = download;
      const objectUrl = window.URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = objectUrl;
      const actualPackaging = response.headers.get("X-Debug-Packaging") || packaging;
      anchor.download = resolveDownloadFilename(
        response,
        `jbod-debug-bundle${actualPackaging === "tar.zst" ? ".tar.zst" : actualPackaging === "tar.gz" ? ".tar.gz" : `.${actualPackaging}`}`
      );
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      window.URL.revokeObjectURL(objectUrl);
      const outcome = describeMaintenanceOutcome({
        stopped: response.headers.get("X-Admin-Stopped-Containers"),
        restarted: response.headers.get("X-Admin-Restarted-Containers"),
        failures: response.headers.get("X-Admin-Restart-Failures"),
      });
      const scrubbed = [];
      if (response.headers.get("X-Debug-Scrub-Secrets") === "true") {
        scrubbed.push("secrets");
      }
      if (response.headers.get("X-Debug-Scrub-Disk-Identifiers") === "true") {
        scrubbed.push("disk identifiers");
      }
      const scrubLabel = scrubbed.length ? `Scrubbed ${scrubbed.join(" + ")}` : "Raw";
      renderMaintenanceResult(elements.debugExportResult, `${scrubLabel} ${actualPackaging} debug bundle exported`, outcome);
      if (outcome.ok) {
        setBanner(`${scrubLabel} debug bundle exported as ${actualPackaging}.`, "success");
      } else {
        setBanner(`${scrubLabel} debug bundle exported as ${actualPackaging}, but ${outcome.sentence} Use the Start button in the export result.`, "error");
      }
      await refreshState({ quiet: true });
    } catch (error) {
      if (elements.debugExportResult) {
        elements.debugExportResult.textContent = `Debug export failed: ${error.message || error}`;
      }
      setBanner(`Debug bundle export failed: ${error.message || error}`, "error");
    } finally {
      syncBackupControls();
    }
  }

  function describeBackupInspection(inspection) {
    const counts = inspection?.aggregate_counts || {};
    const history = counts.history && typeof counts.history === "object" ? counts.history : null;
    const historyRows = history
      ? (Number(history.event_count) || 0) + (Number(history.metric_sample_count) || 0)
      : null;
    const countItem = (value, singular, plural = `${singular}s`) => (
      Number.isFinite(Number(value)) && value !== null
        ? `${Number(value).toLocaleString()} ${Number(value) === 1 ? singular : plural}`
        : ""
    );
    const parts = [
      countItem(counts.systems, "system"),
      countItem(counts.profiles, "layout"),
      countItem(counts.storage_views, "storage view"),
      countItem(counts.mappings, "saved mapping"),
      historyRows === null ? "" : countItem(historyRows, "history row"),
    ].filter(Boolean);
    const exportedAt = inspection?.exported_at ? formatLocalTimestamp(inspection.exported_at) : "";
    const mode = inspection?.encryption_mode === "encrypted" ? "encrypted" : "not encrypted";
    return `This backup contains ${parts.length ? parts.join(", ") : "no recognised data"}${exportedAt ? `, exported ${exportedAt}` : ""} (${mode}).`;
  }

  function describeBackupRestoreConfirmation(inspection) {
    return `${describeBackupInspection(inspection)}\n\n` +
      (inspection?.app_version_note ? `${inspection.app_version_note}\n\n` : "") +
      "Restoring replaces the selected settings, mappings and history. Populated SSH and TLS folders are kept whole, not merged. Existing host pins stay in place. Continue?";
  }

  function confirmActionDialog(title, message, confirmLabel = "Continue", fallbackFocus = null) {
    const dialog = elements.backupUnpausedRestoreDialog;
    const confirmBtn = elements.backupUnpausedRestoreConfirm;
    const cancelBtn = elements.backupUnpausedRestoreCancel;
    if (!dialog || !confirmBtn || !cancelBtn || dialog.open) return Promise.resolve(false);
    if (elements.backupUnpausedRestoreTitle && title) elements.backupUnpausedRestoreTitle.textContent = title;
    if (elements.backupUnpausedRestoreRisk) elements.backupUnpausedRestoreRisk.textContent = message;
    confirmBtn.textContent = confirmLabel;
    const returnFocus = document.activeElement || fallbackFocus || null;
    return new Promise((resolve) => {
      let settled = false;
      const finish = (accepted) => {
        if (settled) return;
        settled = true;
        confirmBtn.removeEventListener("click", onConfirm);
        cancelBtn.removeEventListener("click", onCancel);
        dialog.removeEventListener("cancel", onDialogCancel);
        if (typeof dialog.close === "function" && dialog.open) dialog.close();
        else dialog.removeAttribute("open");
        if (returnFocus && returnFocus.isConnected !== false) returnFocus.focus?.();
        else fallbackFocus?.focus?.();
        resolve(accepted);
      };
      const onConfirm = () => finish(true);
      const onCancel = () => finish(false);
      const onDialogCancel = (event) => { event.preventDefault?.(); finish(false); };
      confirmBtn.addEventListener("click", onConfirm);
      cancelBtn.addEventListener("click", onCancel);
      dialog.addEventListener("cancel", onDialogCancel);
      if (typeof dialog.showModal === "function") dialog.showModal();
      else dialog.setAttribute("open", "");
      cancelBtn.focus?.();
    });
  }

  function confirmUnpausedRestore() {
    return confirmActionDialog("Restore without pausing services", UNPAUSED_RESTORE_RISK, "Restore anyway", elements.backupImportButton);
  }

  function importBackup() {
    return runBackupOperation("importBackup", runImportBackup);
  }

  async function runImportBackup() {
    const file = readSelectedImportFile();
    const passphrase = readOptionalSecretValue(elements.backupImportPassphrase);
    if (!file) {
      setBanner("Choose a backup file before importing.", "error");
      return;
    }
    if (elements.backupImportButton) {
      elements.backupImportButton.disabled = true;
    }
    if (elements.backupImportResult) {
      elements.backupImportResult.textContent = `Inspecting ${file.name} before import...`;
    }
    try {
      const stopServices = Boolean(elements.backupImportStopToggle?.checked);
      const restartServices = stopServices && Boolean(elements.backupImportRestartToggle?.checked);
      const secretHeaders = passphrase !== null
        ? { "X-Backup-Passphrase-Base64": encodeUtf8Base64(passphrase) }
        : {};
      const { response: inspectionResponse, body: inspection } = await fetchWithTimeout("/api/admin/backup/inspect", {
        timeoutMs: BACKUP_TRANSFER_TIMEOUT_MS,
        readBody: readJsonResponse,
        method: "POST",
        headers: {
          "Content-Type": "application/octet-stream",
          ...secretHeaders,
        },
        body: file,
      });
      if (!inspectionResponse.ok || inspection?.ok === false) {
        throw new Error(
          describeApiError(inspection?.detail) ||
          `Inspection failed with ${inspectionResponse.status}`
        );
      }
      if (
        !["encrypted", "plaintext"].includes(inspection?.encryption_mode) ||
        !inspection?.inspection_receipt
      ) {
        throw new Error("The backup check did not finish. Try the restore again.");
      }
      const confirmed = await confirmActionDialog("Restore from this backup?", describeBackupRestoreConfirmation(inspection), "Restore", elements.backupImportButton);
      if (!confirmed) {
        return;
      }
      const withoutDocker = Boolean(state.restoreWithoutDocker);
      if (withoutDocker) {
        const confirmedUnpaused = await confirmUnpausedRestore();
        if (!confirmedUnpaused) {
          if (elements.backupImportResult) {
            elements.backupImportResult.textContent = "Restore cancelled.";
          }
          return;
        }
      }
      if (elements.backupImportResult) {
        elements.backupImportResult.textContent = `Importing inspected ${file.name}...`;
      }
      const importQuery = withoutDocker
        ? "stop_services=false&restart_services=false&confirm_unpaused=true"
        : `stop_services=${String(stopServices)}&restart_services=${String(restartServices)}`;
      const payload = await fetchBackupRestore(
        `/api/admin/backup/import?${importQuery}`,
        {
          timeoutMs: BACKUP_TRANSFER_TIMEOUT_MS,
          method: "POST",
          headers: {
            "Content-Type": "application/octet-stream",
            ...secretHeaders,
            "X-Backup-Expected-Encryption": inspection.encryption_mode,
            "X-Backup-Inspection-Receipt": inspection.inspection_receipt,
          },
          body: file,
        }
      );
      state.systems = Array.isArray(payload.systems) ? payload.systems : state.systems;
      state.defaultSystemId = payload.default_system_id;
      const outcome = describeMaintenanceOutcome({
        stopped: payload.stopped_containers,
        restarted: payload.restarted_containers,
        failures: restartFailureKeys(payload.restart_failures),
      });
      const preservedAbsentGroups = Array.isArray(payload.preserved_absent_groups)
        ? payload.preserved_absent_groups.filter(Boolean)
        : [];
      const preservedAbsentDetail = preservedAbsentGroups.length
        ? ` Preserved live data for source-absent groups: ${preservedAbsentGroups.join(", ")}.`
        : "";
      const extraDetail = preservedAbsentDetail + payload.restoreDetail;
      const contents = describeBackupContents(importedBackupGroupKeys(payload));
      const what = contents ? ` (${contents})` : "";
      renderMaintenanceResult(elements.backupImportResult, `Imported ${file.name}${what}`, outcome);
      if (elements.backupImportResult && extraDetail) {
        elements.backupImportResult.append(extraDetail);
      }
      if (!outcome.ok) {
        setBanner(`Backup imported from ${file.name}${what}, but ${outcome.sentence} Use the Start button in the import result.${extraDetail}`, "error");
      } else if (extraDetail) {
        setBanner(`Backup imported from ${file.name}${what}.${extraDetail}`, payload.history_follow_up ? "warning" : "info");
      } else {
        setBanner(`Backup imported from ${file.name}${what}.`, "success");
      }
      try {
        await refreshState({ quiet: true });
      } catch (_) {
        setBanner(`Backup imported from ${file.name}${what}, but the page could not refresh. Refresh to check the current settings and service status.${extraDetail}`, "error");
      }
    } catch (error) {
      const message = describeBackupRestoreFailure(error, file.name);
      if (elements.backupImportResult) {
        elements.backupImportResult.textContent = message;
      }
      setBanner(message, "error");
      if (error?.status && !error.outcomeUnknown) {
        // Docker control may have come or gone; offer what the server accepts now.
        await refreshState({ quiet: true, failureMessage: message });
      }
    } finally {
      if (elements.backupImportButton) {
        elements.backupImportButton.disabled = Boolean(state.sessionStopped);
      }
    }
  }

  async function createDemoSystem() {
    if (elements.setupCreateDemoButton) {
      elements.setupCreateDemoButton.disabled = true;
    }
    if (elements.setupResult) {
      elements.setupResult.textContent = "Creating demo builder system...";
    }
    // Opening the created demo belongs to the visit and draft revision that
    // asked for it; later edits or navigation keep their own form (#1042).
    const editorGeneration = state.setupEditorGeneration;
    const draftRevision = state.setupDraftRevision;
    const ownsEditor = () => state.setupEditorGeneration === editorGeneration;
    const ownsDraft = () => ownsEditor() && state.setupDraftRevision === draftRevision;
    try {
      let systemId = "demo-builder-lab";
      let suffix = 2;
      while (state.systems.some((system) => system.id === systemId) ||
             state.profiles.some((profile) => profile.id === `${systemId}-chassis`)) {
        systemId = `demo-builder-lab-${suffix++}`;
      }
      const label = "Demo Builder Lab";
      const payload = await fetchJson("/api/admin/system-setup/demo", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ...(systemId ? { system_id: systemId } : {}),
          ...(label ? { label } : {}),
          make_default: false,
          replace_existing: false,
        }),
      });
      requireMutationResult(validDemoSystemResult(payload), "demo system");
      await refreshState({ quiet: true });
      const detail = payload.detail || "Demo builder system created.";
      if (ownsDraft()) {
        state.selectedExistingSystemId = payload.system?.id || state.selectedExistingSystemId;
        const createdSystem = getSystemById(payload.system?.id || "");
        if (createdSystem) {
          loadSystemIntoForm(createdSystem);
        } else {
          renderAll();
        }
        renderSaveResult(elements.setupResult, detail, payload);
      } else if (ownsEditor()) {
        renderSaveResult(elements.setupResult, `${detail} Your newer edits were kept; open it from the saved systems list.`, payload);
      }
      setBanner(`Demo builder system ${payload.system?.label || "saved"}.`, "success");
    } catch (error) {
      const message = describeMutationFailure("Demo builder system creation", error);
      if (ownsEditor() && elements.setupResult) {
        elements.setupResult.textContent = message;
      }
      setBanner(message, "error");
    } finally {
      if (elements.setupCreateDemoButton) {
        elements.setupCreateDemoButton.disabled = Boolean(state.sessionStopped);
      }
    }
  }

  async function purgeOrphanedHistory() {
    if (state.historyPurgePending) return;
    state.historyPurgePending = true;
    let emptyPreview = false;
    if (elements.historyPurgeOrphanedButton) {
      elements.historyPurgeOrphanedButton.disabled = true;
    }
    if (elements.historyPurgeOrphanedResult) {
      elements.historyPurgeOrphanedResult.textContent = "Scanning for orphaned history rows...";
    }
    try {
      const preview = await fetchJson("/api/admin/history/orphaned?wait_for_preview=true", { timeoutMs: HISTORY_MAINTENANCE_TIMEOUT_MS });
      if (!Array.isArray(preview.orphaned_systems) || !preview.purge_preview_token) {
        throw new Error("History preview is unavailable. Retry before purging.");
      }
      const candidates = preview.orphaned_systems;
      if (!candidates.length) {
        emptyPreview = true;
        elements.historyPurgeOrphanedResult.textContent = "No orphaned history rows are available to purge.";
        return;
      }
      const description = candidates.map((item) => `${item.system_id}: ${item.total_rows} rows`).join("\n");
      elements.historyPurgeOrphanedResult.textContent = description;
      if (!(await confirmActionDialog("Permanently delete removed-system history?", `This is irreversible.\n\n${description}\n\nUse adoption instead to preserve history after a rename.`, "Delete history", elements.historyPurgeOrphanedButton))) return;
      const payload = await fetchJson("/api/admin/history/purge-orphaned", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ preview_token: preview.purge_preview_token, confirm_irreversible: true }),
        timeoutMs: HISTORY_MAINTENANCE_TIMEOUT_MS,
      });
      await loadOrphanedHistory({ quiet: true, fresh: true });
      // Nothing left to purge after a confirmed rescan: keep Purge disabled.
      if (!state.orphanedHistoryError && Array.isArray(state.orphanedHistory) && !state.orphanedHistory.length) {
        emptyPreview = true;
      }
      if (elements.historyPurgeOrphanedResult) {
        elements.historyPurgeOrphanedResult.textContent = payload.detail || "Orphaned history scan finished.";
      }
      if (Number(payload.summary?.total_rows || 0) > 0) {
        setBanner("Purged orphaned history rows for removed systems.", "success");
      } else {
        setBanner("No orphaned history rows matched the current config.", "info");
      }
    } catch (error) {
      // A timed-out or interrupted purge may still be running or have committed
      // on the server, so say the outcome is unknown rather than failed.
      const detail = error?.adminOutcome === "unknown" || error?.outcomeUnknown
        ? `Orphaned history purge outcome is unknown. ${error.message || error} Preview again to see what remains.`
        : `Orphaned history purge failed: ${error.message || error}`;
      if (elements.historyPurgeOrphanedResult) {
        elements.historyPurgeOrphanedResult.textContent = detail;
      }
      setBanner(detail, error?.adminOutcome === "unknown" || error?.outcomeUnknown ? "info" : "error");
    } finally {
      state.historyPurgePending = false;
      if (elements.historyPurgeOrphanedButton) {
        elements.historyPurgeOrphanedButton.disabled = emptyPreview || Boolean(state.orphanedHistoryCounting) || Boolean(state.sessionStopped);
      }
    }
  }

  function loadOrphanedHistory({ quiet = false, render = true, fresh = false } = {}) {
    // One scan at a time: callers join the scan in flight. A caller that just
    // changed history (fresh) instead queues one follow-up scan, so it never
    // reads a result that started before its change.
    if (state.orphanedHistoryPromise) {
      if (!fresh) {
        return state.orphanedHistoryPromise;
      }
      if (!state.orphanedHistoryQueued) {
        state.orphanedHistoryQueued = state.orphanedHistoryPromise
          .catch(() => {})
          .then(() => startOrphanedHistoryScan({ quiet, render }));
      }
      return state.orphanedHistoryQueued;
    }
    return startOrphanedHistoryScan({ quiet, render });
  }

  function startOrphanedHistoryScan({ quiet = false, render = true } = {}) {
    state.orphanedHistoryQueued = null;
    const run = runOrphanedHistoryScan({ quiet, render }).finally(() => {
      if (state.orphanedHistoryPromise === run) {
        state.orphanedHistoryPromise = null;
      }
    });
    state.orphanedHistoryPromise = run;
    return run;
  }

  async function runOrphanedHistoryScan({ quiet = false, render = true } = {}) {
    clearTimeout(state.orphanedHistoryRetry);
    state.orphanedHistoryRetry = null;
    state.orphanedHistoryLoading = true;
    if (elements.historyAdoptButton) {
      elements.historyAdoptButton.disabled = true;
    }
    if (elements.historyAdoptResult && !state.orphanedHistoryCounting) {
      elements.historyAdoptResult.textContent = "Scanning for removed-system history that can be adopted...";
    }
    try {
      const payload = await fetchJson("/api/admin/history/orphaned", { timeoutMs: HISTORY_MAINTENANCE_TIMEOUT_MS });
      if (payload.status === "counting") {
        state.orphanedHistoryCounting = true;
        if (elements.historyAdoptResult) {
          elements.historyAdoptResult.textContent = `Still counting removed-system history (${payload.elapsed_seconds}s elapsed). You can keep using Admin.`;
        }
        if (elements.historyPurgeOrphanedButton) elements.historyPurgeOrphanedButton.disabled = true;
        state.orphanedHistoryRetry = setTimeout(() => {
          if (!state.sessionStopped) return loadOrphanedHistory({ quiet: true, render });
        }, 5000);
        return;
      }
      state.orphanedHistoryCounting = false;
      if (!Array.isArray(payload.orphaned_systems)) throw new Error("Invalid history source response. Retry the scan.");
      state.orphanedHistory = payload.orphaned_systems;
      state.orphanedHistoryError = false;
      if (elements.historyPurgeOrphanedButton) {
        elements.historyPurgeOrphanedButton.disabled = Boolean(state.historyPurgePending) || !state.orphanedHistory.length;
      }
      if (elements.historyAdoptResult) {
        elements.historyAdoptResult.textContent = state.orphanedHistory.length
          ? "Pick one removed system id and one current saved system id to rewrite the saved history ownership."
          : "No orphaned history rows are available to adopt right now.";
      }
      if (render) {
        renderHistoryMaintenance();
      }
    } catch (error) {
      state.orphanedHistoryCounting = false;
      state.orphanedHistoryError = true;
      if (elements.historyAdoptResult) {
        elements.historyAdoptResult.textContent = `Unable to inspect removed-system history: ${error.message || error}`;
      }
      if (!quiet) {
        setBanner(`Unable to inspect removed-system history: ${error.message || error}`, "error");
      }
    } finally {
      state.orphanedHistoryLoading = false;
      if (render) {
        renderHistoryMaintenance();
      }
    }
  }

  async function adoptRemovedSystemHistory() {
    const sourceSystem = (Array.isArray(state.orphanedHistory) ? state.orphanedHistory : []).find(
      (item) => item.system_id === (elements.historyAdoptSourceSelect?.value || state.selectedHistoryAdoptSourceId)
    );
    const targetSystem = getSystemById(elements.historyAdoptTargetSelect?.value || state.selectedHistoryAdoptTargetId);
    if (!sourceSystem) {
      setBanner("Choose removed-system history to adopt first.", "error");
      return;
    }
    if (!targetSystem) {
      setBanner("Choose the saved system that should own the adopted history.", "error");
      return;
    }

    const confirmation = await confirmActionDialog(
      "Adopt removed-system history?",
      `Adopt saved history from ${sourceSystem.system_label || sourceSystem.system_id} into ${targetSystem.label || targetSystem.id}?\n\nThis rewrites the saved history ownership from the removed system id into the selected saved system id.`,
      "Adopt history",
      elements.historyAdoptButton
    );
    if (!confirmation) {
      return;
    }

    state.historyAdoptPending = true;
    if (elements.historyAdoptButton) {
      elements.historyAdoptButton.disabled = true;
    }
    if (elements.historyAdoptSourceSelect) {
      elements.historyAdoptSourceSelect.disabled = true;
    }
    if (elements.historyAdoptTargetSelect) {
      elements.historyAdoptTargetSelect.disabled = true;
    }
    if (elements.historyAdoptResult) {
      elements.historyAdoptResult.textContent = `Adopting ${sourceSystem.system_label || sourceSystem.system_id} into ${targetSystem.label || targetSystem.id}...`;
    }

    try {
      // Adoption rewrites history rows like a purge, so it gets the same long
      // maintenance deadline instead of the 60-second default (#1043).
      const payload = await fetchJson("/api/admin/history/adopt-removed-system", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          source_system_id: sourceSystem.system_id,
          target_system_id: targetSystem.id,
        }),
        timeoutMs: HISTORY_MAINTENANCE_TIMEOUT_MS,
      });
      const refreshed = Array.isArray(payload.orphaned_systems);
      if (refreshed) {
        state.orphanedHistory = payload.orphaned_systems;
      }
      // Keep last-known rows visible but unavailable until an explicit scan.
      state.orphanedHistoryError = !refreshed;
      const warning = refreshed ? "" : (payload.warning || "Unable to refresh removed-system history. Refresh the history source list before another adoption.");
      state.selectedHistoryAdoptSourceId = state.orphanedHistory[0]?.system_id || "";
      state.selectedHistoryAdoptTargetId = targetSystem.id;
      renderHistoryMaintenance();
      if (elements.historyAdoptResult) {
        elements.historyAdoptResult.textContent = [payload.detail || "Removed-system history adopted.", warning].filter(Boolean).join(" ");
      }
      setBanner(
        [Number(payload.summary?.total_rows || 0) > 0
          ? `Adopted saved history from ${sourceSystem.system_label || sourceSystem.system_id} into ${targetSystem.label || targetSystem.id}.`
          : `No saved history rows matched ${sourceSystem.system_id}.`, warning].filter(Boolean).join(" "),
        !warning && Number(payload.summary?.total_rows || 0) > 0 ? "success" : "info"
      );
    } catch (error) {
      // A timed-out or interrupted adoption may still be running or have
      // committed. Keep the last-known rows but leave Adopt unavailable until a
      // fresh scan reads back what remains.
      const unknown = error?.adminOutcome === "unknown" || error?.outcomeUnknown;
      if (unknown) {
        state.orphanedHistoryError = true;
      }
      const detail = unknown
        ? `History adoption outcome is unknown. ${error.message || error} Refresh the history source list to see what remains before adopting again.`
        : `History adoption failed: ${error.message || error}`;
      if (elements.historyAdoptResult) {
        elements.historyAdoptResult.textContent = detail;
      }
      setBanner(detail, unknown ? "info" : "error");
    } finally {
      state.historyAdoptPending = false;
      renderHistoryMaintenance();
    }
  }

  async function loadSshKeys({ quiet = false } = {}) {
    state.sshKeysLoading = true;
    syncKeyHelp();
    try {
      const payload = await fetchJson("/api/admin/ssh-keys");
      const draftBefore = setupDraftSnapshot();
      state.sshKeys = Array.isArray(payload.keys) ? payload.keys : [];
      state.sshKeyWarnings = payload.ssh_key_warnings || [];
      syncKeyMode();
      recordSetupDraftChange(draftBefore);
      if (!quiet) {
        setBanner("SSH key list refreshed.", "success");
      }
    } catch (error) {
      setBanner(`Unable to refresh SSH keys: ${error.message || error}`, "error");
    } finally {
      state.sshKeysLoading = false;
      syncKeyHelp();
    }
  }

  async function generateSshKey() {
    const desiredName = normalizeKeyName(elements.setupGenerateKeyName?.value) || suggestedKeyName();
    if (!desiredName) {
      setBanner("Enter a key name before generating a new SSH key pair.", "error");
      return;
    }
    if (elements.setupGenerateKeyName) {
      elements.setupGenerateKeyName.value = desiredName;
    }
    setBanner(`Generating SSH key pair ${desiredName}...`);
    const owner = captureAdminEditorOperation("key-generation");
    try {
      const payload = await fetchJson("/api/admin/ssh-keys/generate", {
        method: "POST",
        validateResult: (value) => validGeneratedKeyResult(value, desiredName),
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: desiredName }),
      });
      requireMutationResult(validGeneratedKeyResult(payload, desiredName), "SSH key generation");
      recordAdminEditorOutcome("key-generation", desiredName, "success");
      state.sshKeys = payload.keys;
      state.sshKeyWarnings = payload.ssh_key_warnings || [];
      if (!owner.owns()) return;
      const draftBefore = setupDraftSnapshot();
      renderSshKeyOptions(payload.key?.name || desiredName);
      if (elements.setupSshKeyMode) {
        elements.setupSshKeyMode.value = "reuse";
      }
      syncKeyMode();
      if (elements.setupSshExistingKey && payload.key?.name) {
        elements.setupSshExistingKey.value = payload.key.name;
      }
      applySelectedKey();
      recordSetupDraftChange(draftBefore);
      setBanner(`SSH key pair ${desiredName} generated.`, "success");
    } catch (error) {
      recordAdminEditorOutcome("key-generation", desiredName, error.adminOutcome || "error");
      if (owner.owns()) setBanner(describeMutationFailure("SSH key generation", error), "error");
    }
  }

  async function fetchBootstrapResult(payload) {
    const result = await fetchJson("/api/admin/system-setup/bootstrap", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      acceptPartialResult: (value) => validBootstrapResult(value, payload) && value.ok === false,
      validateResult: (value) => validBootstrapResult(value, payload),
    });
    requireMutationResult(validBootstrapResult(result, payload), "service-account bootstrap");
    return result;
  }

  function showPreflight(result, host) {
    const row = result?.results?.[0];
    if (row?.host !== host || !isNonEmptyString(row.guidance)
      || !(result.ok === false ? row.status === "fail" : result.ok === true && ["pass", "warn"].includes(row.status))) {
      return false;
    }
    if (!elements.setupPreflightResult) return true;
    elements.setupPreflightResult.textContent = `${host} · ${row.status}${row.code ? ` (${row.code})` : ""}`;
    for (const text of row.guidance.split("\n")) {
      const line = document.createElement("div");
      line.textContent = text;
      elements.setupPreflightResult.append(line);
    }
    elements.setupPreflightResult.hidden = false;
    return true;
  }

  function offerHostKeyReview(owner, row, port, systemId) {
    const {host, fingerprint, previous_fingerprint: previous} = row;
    const valid = (value) => typeof value === "string" && /^SHA256:[A-Za-z0-9+/]{43}$/.test(value);
    if (row.port !== port || !valid(fingerprint) || (previous !== null && !valid(previous))) return;
    const button = previous ? elements.setupReplaceHostKey : elements.setupTrustHostKey;
    const action = previous ? "replace" : "trust";
    button.classList.remove("hidden");
    button.onclick = async () => {
      if (!owner.owns() || state.sessionStopped) return;
      const prompt = previous ? `Replace the saved host key ${previous} for ${host}:${port}?`
        : `Trust this host key for ${host}:${port}?`;
      if (!(await confirmActionDialog(previous ? "Replace saved SSH host key?" : "Trust SSH host key?", `${prompt}\n\n${fingerprint}\n\nContinue only if you independently verified this fingerprint.`, previous ? "Replace host key" : "Trust host key", button))) return;
      if (!owner.owns() || state.sessionStopped) return;
      button.classList.add("hidden");
      button.onclick = null;
      elements.setupPreflightButton.disabled = true;
      try {
        const saved = await fetchJson("/api/admin/ssh-keys/trust-host", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ host, port, system_id: systemId, new_system: !systemId, action, fingerprint, previous_fingerprint: previous }),
          validateResult: (value) => value?.ok === true && value.action === action && value.fingerprint === fingerprint,
        });
        if (!owner.owns()) return;
        elements.setupPreflightResult.textContent = `Saved ${saved.fingerprint} for ${host}:${port}.`;
        elements.setupBootstrapResult.textContent = "Run Check setup again before setting up the user.";
      } catch (error) {
        if (owner.owns()) elements.setupBootstrapResult.textContent = describeMutationFailure("SSH host key trust", error);
      } finally {
        if (owner.owns()) elements.setupPreflightButton.disabled = Boolean(state.sessionStopped);
      }
    };
  }

  async function bootstrapServiceAccount(checkOnly = false) {
    let payload;
    try {
      payload = collectBootstrapPayload();
    } catch (error) {
      setBanner(error.message || String(error), "error");
      if (elements.setupBootstrapResult) {
        elements.setupBootstrapResult.textContent = error.message || String(error);
      }
      return;
    }

    const owner = captureAdminEditorOperation("bootstrap");
    for (const button of [elements.setupTrustHostKey, elements.setupReplaceHostKey]) {
      if (button) { button.classList.add("hidden"); button.onclick = null; }
    }
    let blocked = false;
    const transportFailure = (code) => [
      "timeout", "connection_refused", "host_unreachable", "dns_failed", "ssh_transport_failed", "channel_refused", "protocol_error",
    ].includes(code);
    if (elements.setupBootstrapCleanupHint) elements.setupBootstrapCleanupHint.hidden = true;
    if (elements.setupBootstrapButton) elements.setupBootstrapButton.disabled = true;
    if (elements.setupPreflightButton) elements.setupPreflightButton.disabled = true;
    if (elements.setupPreflightResult) elements.setupPreflightResult.hidden = true;
    if (elements.setupBootstrapResult) {
      elements.setupBootstrapResult.textContent = checkOnly ? `Checking ${payload.host}...`
        : `Bootstrapping ${payload.service_user} on ${payload.host}...`;
    }

    try {
      if (checkOnly) {
        const report = await fetchJson("/api/admin/system-setup/preflight", {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
          acceptPartialResult: (value) => value.ok === false,
        });
        if (!owner.owns()) return;
        const row = report.results?.[0];
        const shown = showPreflight(report, payload.host);
        blocked = !shown || (!report.ok && !transportFailure(row?.code));
        if (elements.setupBootstrapCleanupHint && shown && report.ok && row.removable_grants === true) {
          elements.setupBootstrapCleanupHint.hidden = false;
        }
        if (shown && report.ok === false && row.code === "host_key_rejected") {
          offerHostKeyReview(owner, row, payload.port, payload.system_id);
        }
        if (elements.setupBootstrapResult) {
          let message = "Checks complete. No changes made.";
          if (blocked) message = "Setup blocked. Correct the problem and check again.";
          else if (!report.ok) message = "Check the connection and retry.";
          elements.setupBootstrapResult.textContent = message;
        }
        return;
      }
      if (elements.setupBootstrapCleanup) elements.setupBootstrapCleanup.checked = false;
      const result = await fetchBootstrapResult(payload);
      recordAdminEditorOutcome("bootstrap", payload.host, result.ok ? "success" : "partial");
      if (!owner.owns()) return;
      const showDetail = () => showPreflight(result, payload.host) && elements.setupPreflightResult
        && result.results[0].guidance === result.detail;
      if (!result.ok) {
        const detailShown = showDetail();
        if (elements.setupBootstrapResult) elements.setupBootstrapResult.textContent = detailShown ? "" : result.detail;
        if (elements.setupResult) elements.setupResult.textContent = "Account setup may have completed, but permissions are unverified. Check the host before retrying.";
        setBanner(`Bootstrap partially completed on ${payload.host}. Check the host before retrying.`, "error");
        return;
      }
      const draftBefore = setupDraftSnapshot();
      if (elements.setupSshEnabled) {
        elements.setupSshEnabled.checked = true;
      }
      if (elements.setupSshHost && !elements.setupSshHost.value.trim()) {
        elements.setupSshHost.value = payload.host;
      }
      if (elements.setupBootstrapHost) {
        elements.setupBootstrapHost.value = payload.host;
      }
      if (elements.setupSshUser) {
        elements.setupSshUser.value = result.service_user || payload.service_user;
      }
      if (elements.setupSshPassword) {
        elements.setupSshPassword.value = "";
      }
      if (elements.setupSshSudoPassword) {
        elements.setupSshSudoPassword.value = "";
      }
      if (elements.setupBootstrapPassword) {
        elements.setupBootstrapPassword.value = "";
      }
      syncSshFields();
      maybeLoadRecommendedCommands();
      recordSetupDraftChange(draftBefore);
      owner.advance();
      const detailShown = showDetail();
      scheduleSudoersPreviewRefresh(0);
      if (elements.setupBootstrapResult) {
        const sudoState = result.sudo_rules_installed
          ? `Permissions: ${result.permission_target || result.sudoers_path || "installed"}.`
          : "Permission update skipped.";
        const writeState = result.write_rules_installed
          ? "Identify-light and TrueNAS disk-inventory write actions were granted."
          : "Identify-light and other write actions were not granted and will be refused by the appliance.";
        const detail = result.detail || `Provisioned ${result.service_user || payload.service_user}.`;
        elements.setupBootstrapResult.textContent = detailShown ? `${sudoState} ${writeState}` : `${detail} ${sudoState} ${writeState}`;
      }
      if (result.key_restricted) {
        if (elements.setupResult) elements.setupResult.textContent = "Review SSH key restrictions before saving.";
        setBanner("Service login may be restricted. Review SSH key options before saving.", "warning");
        return;
      }
      if (elements.setupResult) {
        elements.setupResult.textContent = `User ${result.service_user || payload.service_user} is ready. Press Save to keep these settings.`;
      }
      setBanner(`Bootstrap complete for ${result.service_user || payload.service_user}.`, "success");
    } catch (error) {
      if (!checkOnly) recordAdminEditorOutcome("bootstrap", payload.host, error.adminOutcome || "error");
      const shown = owner.owns() && error.preflight && showPreflight(error.preflight, payload.host);
      if (shown) blocked = !transportFailure(error.preflight.results[0].code);
      else if (checkOnly) blocked = true;
      const message = shown && elements.setupPreflightResult
        ? (blocked ? "Setup blocked. Correct the problem and check again." : "Check the connection and retry.")
        : (checkOnly ? error.message : describeMutationFailure("Bootstrap", error));
      if (owner.owns() && elements.setupBootstrapResult) {
        elements.setupBootstrapResult.textContent = message;
      }
      if (owner.owns()) setBanner(message, "error");
    } finally {
      if (owner.owns()) {
        if (elements.setupPreflightButton) elements.setupPreflightButton.disabled = Boolean(state.sessionStopped);
        if (elements.setupBootstrapButton) elements.setupBootstrapButton.disabled = blocked || Boolean(state.sessionStopped)
          || Boolean(elements.setupBootstrapKeyProblem?.textContent);
      }
    }
  }

  async function createSystem() {
    elements.bmcBays?.sync();
    if (elements.bmcBays && !elements.bmcBays.field.reportValidity()) {
      setBanner("Confirm the first BMC bay number in the management controller settings.", "error");
      return;
    }
    const payload = collectSetupPayload({ preserveRedactedSecrets: true });
    if (!payload.label || !payload.truenas_host) {
      setBanner("System label and host are required before saving.", "error");
      return;
    }
    if (payload.ssh_enabled && normalizeKeyMode(elements.setupSshKeyMode?.value) === "generate") {
      setBanner("Press Create key first, or choose another SSH key source.", "error");
      return;
    }
    if (
      payload.ssh_enabled
      && !(payload.replace_existing && payload.ssh_key_path === undefined)
      && normalizeKeyMode(elements.setupSshKeyMode?.value) === "reuse"
      && !getSshKeyByName(elements.setupSshExistingKey?.value)
    ) {
      setBanner("Choose or create an SSH key first.", "error");
      return;
    }
    // Acknowledgement belongs to this visit and revision, not whichever form is
    // visible when the request finishes. Keep the saved-list refresh independent.
    const editorGeneration = state.setupEditorGeneration;
    const draftRevision = state.setupDraftRevision;
    const loadedSystemId = state.loadedSystemId;
    const selectedSystemId = state.selectedExistingSystemId;
    const ownsEditor = () => state.setupEditorGeneration === editorGeneration
      && state.loadedSystemId === loadedSystemId;
    const ownsDraft = () => ownsEditor() && state.setupDraftRevision === draftRevision
      && (elements.setupSystemId?.value?.trim() || null) === (payload.system_id || null);
    const leftBehind = syncApiSecretReentry();
    if (leftBehind && !(await confirmActionDialog(
      "Save without saved secrets?",
      `Save ${payload.system_id || payload.label} without its ${leftBehind}?\n\nSaved keys and passwords stay with ${state.loadedSystemId} and are lost if you delete it. Press Cancel to enter them for the new system first.`,
      "Save anyway",
      elements.setupCreateButton
    ))) {
      return;
    }
    // Work that ran on behind the dialog may have changed the draft; the payload doesn't have that.
    if (!ownsDraft()) {
      setBanner("The form changed while the question was open. Check it and save again.", "warning");
      return;
    }
    if (elements.setupCreateButton) {
      elements.setupCreateButton.disabled = true;
    }
    if (elements.setupResult) {
      elements.setupResult.textContent = `Creating system entry for ${payload.label}...`;
    }
    try {
      const result = await fetchJson("/api/admin/system-setup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      requireMutationResult(validSystemSaveResult(result), "system save");
      const savedThisDraft = ownsDraft();
      // The next Save reads from this list which secrets are kept, also if the refresh below fails.
      state.systems = result.systems;
      if (savedThisDraft) {
        state.setupDirty = false;
        state.loadedSystemId = result.system?.id || state.loadedSystemId;
        // The server fills in or tidies the ID; the next Save must name this system.
        if (elements.setupSystemId) elements.setupSystemId.value = state.loadedSystemId;
        state.viewOrder = payload.view_order;
        redactSecretFields(getSystemById(state.loadedSystemId));
        state.trustedLeafPath = null;
        if (state.selectedExistingSystemId === selectedSystemId) {
          state.selectedExistingSystemId = result.system?.id || state.selectedExistingSystemId;
        }
      }
      state.defaultSystemId = result.default_system_id || state.defaultSystemId;
      if (state.setupEditorGeneration === editorGeneration) {
        renderSaveResult(
          elements.setupResult,
          result.detail || `${result.updated_existing ? "Updated" : "Created"} ${result.system?.label || payload.label}.`,
          result
        );
      }
      updateCreateButton();
      setBanner(`${result.updated_existing ? "Updated" : "Created"} system ${result.system?.label || payload.label}.`, "success");
      await refreshState({ quiet: true });
      syncApiSecretReentry();
      void fetchStorageViewCandidates({ quiet: true });
    } catch (error) {
      // The form draft is left untouched so a rejected save can be fixed and retried.
      const reason = error?.message || String(error);
      const keptDraftNote = /only accepts changes from/.test(reason) ? " Your entries are still in the form." : "";
      const message = `${describeMutationFailure("System setup", error)}${keptDraftNote}`;
      if (ownsEditor() && elements.setupResult) {
        elements.setupResult.textContent = message;
      }
      setBanner(message, "error");
    } finally {
      if (elements.setupCreateButton) {
        elements.setupCreateButton.disabled = Boolean(state.sessionStopped);
      }
    }
  }

  async function deleteSelectedSystem() {
    const selectedSystem = getSystemById(elements.existingSystemSelect?.value || state.selectedExistingSystemId);
    if (!selectedSystem) {
      setBanner("Choose a saved system first.", "error");
      return;
    }
    if (selectedSystem.delete_blocked_reason) {
      setBanner(selectedSystem.delete_blocked_reason, "error");
      return;
    }

    const deletingLoadedSystem = selectedSystem.id === state.loadedSystemId;
    const deletingDefaultSystem = selectedSystem.id === state.defaultSystemId;
    const purgeHistory = Boolean(elements.existingSystemDeleteHistoryToggle?.checked);
    const owner = captureAdminEditorOperation("system-delete", { selection: true });
    if (purgeHistory && historyRowCountForSystem(selectedSystem.id) === null) {
      await loadHistoryRowCounts({ quiet: true });
      if (!owner.owns()) return;
      renderExistingSystems();
    }
    const historyRows = historyRowCountForSystem(selectedSystem.id);
    const warningBits = [
      deletingLoadedSystem ? "It is open in the form right now." : null,
      deletingDefaultSystem ? "It is the system shown first." : null,
      "This removes the system from this app.",
      purgeHistory
        ? (historyRows === null
          ? "Its history will be deleted too."
          : `Its history (${historyRows.toLocaleString()} row${historyRows === 1 ? "" : "s"}) will be deleted too.`)
        : "Its history is kept.",
    ].filter(Boolean);
    const confirmation = await confirmActionDialog(`Delete ${selectedSystem.label || selectedSystem.id}?`, warningBits.join(" "), "Delete system", elements.existingSystemDeleteButton);
    if (!confirmation) {
      return;
    }

    if (elements.existingSystemDeleteButton) {
      elements.existingSystemDeleteButton.disabled = true;
    }
    if (elements.existingSystemDeleteHistoryToggle) {
      elements.existingSystemDeleteHistoryToggle.disabled = true;
    }
    if (elements.setupResult) {
      elements.setupResult.textContent = purgeHistory
        ? `Deleting ${selectedSystem.label || selectedSystem.id} and its history...`
        : `Deleting ${selectedSystem.label || selectedSystem.id}...`;
    }

    try {
      const params = new URLSearchParams();
      if (purgeHistory) {
        params.set("purge_history", "true");
      }
      const payload = await fetchJson(
        `/api/admin/system-setup/${encodeURIComponent(selectedSystem.id)}${params.size ? `?${params.toString()}` : ""}`,
        {
          method: "DELETE",
          validateResult: (value) => validSystemDeleteResult(value, selectedSystem.id, purgeHistory),
        }
      );
      requireMutationResult(validSystemDeleteResult(payload, selectedSystem.id, purgeHistory), "system delete");
      recordAdminEditorOutcome("system-delete", selectedSystem.id, "success");
      const ownsDraft = owner.owns();
      state.systems = payload.systems;
      state.defaultSystemId = payload.default_system_id;
      state.runtime = payload.runtime || state.runtime;

      if (deletingLoadedSystem && ownsDraft) {
        resetSetupForm();
        owner.advance();
      } else {
        if (ownsDraft && state.selectedExistingSystemId === selectedSystem.id) {
          state.selectedExistingSystemId = state.defaultSystemId || state.systems[0]?.id || "";
        }
        if (ownsDraft) renderExistingSystems();
        else renderExistingSystemCatalog();
      }

      if (state.historyRowCounts) delete state.historyRowCounts[selectedSystem.id];
      if (!ownsDraft) return;

      renderSaveResult(
        elements.setupResult,
        payload.detail || `Removed ${payload.deleted_label || selectedSystem.label || selectedSystem.id}.`,
        payload
      );
      if (elements.existingSystemDeleteHistoryToggle) {
        elements.existingSystemDeleteHistoryToggle.checked = false;
      }
      owner.advance();
      if (payload.history_purge?.requested && !payload.history_purge.ok) {
        setBanner(
          `Deleted ${payload.deleted_label || selectedSystem.label || selectedSystem.id}, but its history could not be deleted: ${payload.history_purge.detail || "unknown error"}`,
          "error"
        );
      } else if (payload.history_purge?.requested) {
        const deletedRows = Number(payload.history_purge.summary?.total_rows || 0);
        const suffix = deletedRows > 0
          ? ` and its history (${deletedRows.toLocaleString()} row${deletedRows === 1 ? "" : "s"})`
          : "; it had no saved history";
        setBanner(`Deleted ${payload.deleted_label || selectedSystem.label || selectedSystem.id}${suffix}.`, "success");
      } else {
        setBanner(`Deleted ${payload.deleted_label || selectedSystem.label || selectedSystem.id}. Its history is kept.`, "success");
      }
    } catch (error) {
      recordAdminEditorOutcome("system-delete", selectedSystem.id, error.adminOutcome || "error");
      const message = describeMutationFailure("System delete", error);
      if (owner.owns() && elements.setupResult) {
        elements.setupResult.textContent = message;
      }
      if (owner.owns()) setBanner(message, "error");
    } finally {
      const currentSelectedSystem = getSystemById(elements.existingSystemSelect?.value || state.selectedExistingSystemId);
      if (owner.owns() && elements.existingSystemDeleteButton) {
        elements.existingSystemDeleteButton.disabled = !currentSelectedSystem || Boolean(state.sessionStopped);
      }
      if (owner.owns() && elements.existingSystemDeleteHistoryToggle) {
        elements.existingSystemDeleteHistoryToggle.disabled = !currentSelectedSystem;
        if (!currentSelectedSystem) {
          elements.existingSystemDeleteHistoryToggle.checked = false;
        }
      }
    }
  }

  async function saveCustomProfile() {
    const sourceProfile = currentBuilderSourceProfile();
    const draft = readProfileBuilderDraft();
    if (!sourceProfile) {
      setBanner(missingBuilderSourceText(), "error");
      return;
    }
    if (!draft?.label || !draft?.id) {
      setBanner("Enter both a custom profile label and id before saving.", "error");
      return;
    }
    if (Number(draft.slot_count) > Number(draft.rows) * Number(draft.columns)) {
      setBanner("Bay count can't be more than rows x columns.", "error");
      return;
    }
    const layoutResolution = resolveBuilderDraftLayout(draft, sourceProfile);
    if (layoutResolution.error) {
      setBanner(`Builder layout needs fixes before save: ${layoutResolution.error}`, "error");
      if (elements.profileBuilderResult) {
        elements.profileBuilderResult.textContent = `Builder layout needs fixes before save: ${layoutResolution.error}`;
      }
      return;
    }

    const payloadBody = {
      source_profile_id: draft.source_profile_id,
      id: draft.id,
      label: draft.label,
      eyebrow: draft.eyebrow,
      summary: draft.summary,
      panel_title: draft.panel_title,
      edge_label: draft.edge_label,
      face_style: draft.face_style,
      latch_edge: draft.latch_edge,
      bay_size: draft.bay_size,
      rows: draft.rows,
      columns: draft.columns,
      slot_count: draft.slot_count,
      row_groups: draft.row_groups,
      slot_layout: layoutResolution.slotLayoutForSave,
    };
    if (draft.slot_number_base !== inheritedFirstBay(draft, sourceProfile)) {
      payloadBody.slot_number_base = draft.slot_number_base;
    }

    const owner = captureAdminEditorOperation("profile-save", { builder: true });
    if (elements.profileBuilderSaveButton) {
      elements.profileBuilderSaveButton.disabled = true;
    }
    if (elements.profileBuilderResult) {
      elements.profileBuilderResult.textContent = `Saving custom profile ${draft.label}...`;
    }

    try {
      const payload = await fetchJson("/api/admin/profiles", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payloadBody),
      });
      requireMutationResult(validProfileSaveResult(payload), "custom profile save");
      recordAdminEditorOutcome("profile-save", draft.id, "success");
      const savedProfileId = payload.profile.id;
      const refreshed = await refreshState({ quiet: true, canPublish: owner.owns, catalogOnly: true, catalogOwner: owner });
      if (!owner.owns()) return;
      if (refreshed === false) {
        const message = `Saved custom profile ${savedProfileId}, but catalog refresh is unavailable. Draft retained; refresh state before making further changes.`;
        renderSaveResult(elements.profileBuilderResult, message, payload);
        setBanner(message, "info");
        return;
      }
      {
        const draftBefore = setupDraftSnapshot();
        renderProfileOptions();
        state.loadedBuilderProfileId = savedProfileId;
        state.selectedProfileId = savedProfileId;
        if (elements.setupProfile) {
          elements.setupProfile.value = savedProfileId;
          // Shows a card or rear-group layout as Current, or drops a stale
          // Current option (#952).
          renderProfileOptions();
        }
        recordSetupDraftChange(draftBefore);
        owner.advance();
      }
      const refreshedProfile = getProfileById(savedProfileId);
      if (refreshedProfile) {
        loadProfileIntoBuilder(refreshedProfile);
      } else {
        renderProfileBuilder();
      }
      owner.advance();
      renderProfilePreview();
      renderProfileCatalog();
      renderStorageViews();
      renderSaveResult(elements.profileBuilderResult, payload.detail || `Saved custom profile ${savedProfileId}.`, payload);
      setBanner(
        payload.updated_existing
          ? `Updated custom profile ${payload.profile?.label || savedProfileId}.`
          : `Saved custom profile ${payload.profile?.label || savedProfileId}.`,
        "success"
      );
    } catch (error) {
      recordAdminEditorOutcome("profile-save", draft.id, error.adminOutcome || "error");
      const message = describeMutationFailure("Custom profile save", error);
      if (owner.owns() && elements.profileBuilderResult) {
        elements.profileBuilderResult.textContent = message;
      }
      if (owner.owns()) setBanner(message, "error");
    } finally {
      if (owner.owns() && elements.profileBuilderSaveButton) {
        elements.profileBuilderSaveButton.disabled = Boolean(state.sessionStopped);
      }
    }
  }

  async function deleteCustomProfile() {
    const profileId = state.loadedBuilderProfileId || elements.profileBuilderId?.value?.trim() || "";
    const profile = getProfileById(profileId);
    if (!profile || !profile.is_custom) {
      setBanner("Load a saved custom profile into the builder first if you want to delete it.", "error");
      return;
    }
    const referenceCount = profileReferenceCount(profile);
    if (referenceCount > 0) {
      const message = `${profile.label || profile.id} is ${describeProfileReferences(referenceCount).toLowerCase()}. Move them to another profile before deleting it.`;
      if (elements.profileBuilderResult) {
        elements.profileBuilderResult.textContent = message;
      }
      setBanner(message, "error");
      return;
    }

    const owner = captureAdminEditorOperation("profile-delete", { builder: true });
    const confirmation = await confirmActionDialog(`Delete custom profile ${profile.label || profile.id}?`, "This removes it from profiles.yaml.", "Delete layout", elements.profileBuilderDeleteButton);
    if (!confirmation || !owner.owns()) {
      return;
    }

    const submittedCatalog = state.profiles;
    if (elements.profileBuilderDeleteButton) {
      elements.profileBuilderDeleteButton.disabled = true;
    }
    if (elements.profileBuilderResult) {
      elements.profileBuilderResult.textContent = `Deleting custom profile ${profile.label || profile.id}...`;
    }

    try {
      const payload = await fetchJson(`/api/admin/profiles/${encodeURIComponent(profile.id)}`, {
        method: "DELETE",
        validateResult: (value) => validProfileDeleteResult(value, profile.id),
      });
      requireMutationResult(validProfileDeleteResult(payload, profile.id), "custom profile delete");
      recordAdminEditorOutcome("profile-delete", profile.id, "success");
      const refreshed = await refreshState({ quiet: true, canPublish: owner.owns, catalogOnly: true, catalogOwner: owner });
      if (!owner.owns()) return;
      if (refreshed === false) {
        // Reconcile only the catalog captured before DELETE. A successful
        // state read replaces that object, even for an equal snapshot, and
        // takes precedence over this fallback, including a recreated same ID.
        if (state.profiles === submittedCatalog) {
          state.profiles = payload.profiles;
        }
      }
      // The successful read already reconciled its catalog. A current-owner
      // fallback must do the same against whichever catalog remains authoritative.
      // Advance only after our synchronous edit, preserving our own finalizer.
      const draftBefore = setupDraftSnapshot();
      renderProfileSetupDependencies();
      recordSetupDraftChange(draftBefore);
      owner.advance();
      if (refreshed === false) {
        const message = `Deleted custom profile ${profile.label || profile.id}, but catalog refresh is unavailable. Draft retained; refresh state before making further changes.`;
        renderSaveResult(elements.profileBuilderResult, message, payload);
        setBanner(message, "info");
        return;
      }
      resetProfileBuilder({ keepResult: true });
      owner.advance();
      renderSaveResult(elements.profileBuilderResult, payload.detail || `Deleted custom profile ${profile.label || profile.id}.`, payload);
      setBanner(`Deleted custom profile ${profile.label || profile.id}.`, "success");
    } catch (error) {
      recordAdminEditorOutcome("profile-delete", profile.id, error.adminOutcome || "error");
      const message = describeMutationFailure("Custom profile delete", error);
      if (owner.owns() && elements.profileBuilderResult) {
        elements.profileBuilderResult.textContent = message;
      }
      if (owner.owns()) setBanner(message, "error");
    } finally {
      if (owner.owns()) renderProfileBuilder();
    }
  }

  function reconcileStorageViewProfilePins() {
    // Every unsaved view is submitted, including views outside the editor.
    // Reconcile only missing IDs against the admitted catalog; a newer read
    // may have recreated the deleted ID. Keep all unrelated model/raw fields.
    state.storageViews.forEach((storageView) => {
      if (storageView.profile_id && !getProfileById(storageView.profile_id)) {
        storageView.profile_id = "";
      }
    });
  }

  function renderProfileSetupDependencies() {
    reconcileStorageViewProfilePins();
    renderProfileOptions();
    renderProfilePreview();
    renderProfileCatalog();
    // Refresh catalog-derived storage choices/geometry, not the full editor:
    // syncStorageViewEditorFromState would replace unrelated raw input drafts.
    renderStorageViewTemplateOptions();
    renderStorageViewList();
    renderStorageViewPreview();
  }

  function renderAll({ trackSetupDraft = true } = {}) {
    // Refresh can remove a selected profile/key or derive SSH defaults. Loading
    // a system/resetting uses its own generation and does not call this path.
    const draftBefore = trackSetupDraft ? setupDraftSnapshot() : null;
    updateAdminMeta();
    renderConfigurationWarnings();
    renderAdminView();
    renderBackupPaths();
    renderHistoryMaintenance();
    renderRuntimeCards();
    renderRuntimeBehaviorSettings();
    renderExistingSystems();
    reconcileStorageViewProfilePins();
    renderProfileOptions();
    renderProfilePreview();
    renderProfileCatalog();
    renderProfileBuilder();
    renderQuantastorHaSection();
    renderEsxiHostPrepPackages(state.selectedEsxiHostPrepToken);
    renderStorageViews();
    syncPlatformHelp();
    syncVerifySslHelp();
    syncTlsServerNameHelp();
    renderTlsServerNameSuggestions();
    renderTlsTrustStatus();
    renderTlsInspection();
    syncBackupControls();
    syncSshFields();
    updateCreateButton();
    scheduleSudoersPreviewRefresh(0);
    if (trackSetupDraft) {
      recordSetupDraftChange(draftBefore);
    }
    lockActionsIfStopped();
  }

  function bindEvents() {
    elements.adminViewButtons.forEach((button) => {
      button.addEventListener("click", () => {
        setAdminView(button.dataset.adminViewButton || "operations");
      });
    });
    elements.adminViewSwitches.forEach((button) => {
      button.addEventListener("click", () => {
        setAdminView(button.dataset.adminViewSwitch || "operations");
      });
    });
    window.addEventListener("popstate", () => {
      setAdminView(new URLSearchParams(window.location.search).get("view"), { updateUrl: false });
    });
    window.addEventListener("pagehide", () => cancelAllRuntimeActionPolling());
    elements.refreshStateButton?.addEventListener("click", () => {
      void refreshState();
    });

    elements.runtimeCards?.addEventListener("click", (event) => {
      const button = event.target.closest("[data-runtime-action]");
      if (!button) {
        return;
      }
      void confirmRuntimeAction(button.dataset.containerKey, button.dataset.runtimeAction, button);
    });
    elements.runtimeBehaviorSaveButton?.addEventListener("click", () => {
      void saveRuntimeBehaviorSettings();
    });
    elements.runtimeBehaviorDiscardButton?.addEventListener("click", () => {
      discardRuntimeBehaviorDraft();
    });

    elements.backupPathList?.addEventListener("click", (event) => {
      const button = event.target.closest("[data-path-key][data-bundle-type='backup']");
      if (!button) {
        return;
      }
      toggleBundlePathSelection("backup", button.dataset.pathKey || "");
    });
    elements.debugPathList?.addEventListener("click", (event) => {
      const button = event.target.closest("[data-path-key][data-bundle-type='debug']");
      if (!button) {
        return;
      }
      toggleBundlePathSelection("debug", button.dataset.pathKey || "");
    });
    elements.backupEncryptToggle?.addEventListener("change", () => {
      state.backupManualEncrypt = Boolean(elements.backupEncryptToggle?.checked);
      syncBackupControls();
    });
    elements.backupExportPassphrase?.addEventListener("input", syncBackupControls);
    elements.backupPackaging?.addEventListener("change", () => {
      if (!bundleHasLockedSelection("backup") && elements.backupPackaging?.value && elements.backupPackaging.value !== "7z") {
        state.backupLastPlainPackaging = elements.backupPackaging.value;
      }
      if (elements.backupEncryptToggle?.checked) {
        // An explicit tar.zst/7z choice for an encrypted FULL backup is kept.
        state.backupForced7z = false;
      }
      syncBackupControls();
    });
    elements.debugScrubSecretsToggle?.addEventListener("change", () => {
      syncBackupControls();
      renderBackupPaths();
    });
    elements.debugScrubIdentifiersToggle?.addEventListener("change", () => {
      syncBackupControls();
      renderBackupPaths();
    });
    elements.debugEncryptToggle?.addEventListener("change", () => {
      state.debugManualEncrypt = Boolean(elements.debugEncryptToggle?.checked);
      syncBackupControls();
    });
    elements.debugExportPassphrase?.addEventListener("input", syncBackupControls);
    elements.debugPackaging?.addEventListener("change", () => {
      if (!bundleHasLockedSelection("debug") && elements.debugPackaging?.value && elements.debugPackaging.value !== "7z") {
        state.debugLastPlainPackaging = elements.debugPackaging.value;
      }
    });
    elements.backupExportStopToggle?.addEventListener("change", syncBackupControls);
    elements.backupImportStopToggle?.addEventListener("change", syncBackupControls);
    elements.debugExportStopToggle?.addEventListener("change", syncBackupControls);
    elements.backupExportButton?.addEventListener("click", () => {
      void exportBackup();
    });
    elements.debugExportButton?.addEventListener("click", () => {
      void exportDebugBundle();
    });
    elements.backupImportPickButton?.addEventListener("click", () => {
      elements.backupImportFile?.click();
    });
    elements.backupImportFile?.addEventListener("change", () => {
      const file = readSelectedImportFile();
      if (elements.backupImportFileLabel) {
        elements.backupImportFileLabel.textContent = file ? file.name : "No file selected";
      }
    });
    elements.backupImportButton?.addEventListener("click", () => {
      void importBackup();
    });
    elements.historyPurgeOrphanedButton?.addEventListener("click", () => {
      void purgeOrphanedHistory();
    });
    elements.historyAdoptButton?.addEventListener("click", () => {
      void adoptRemovedSystemHistory();
    });
    elements.historyAdoptSourceSelect?.addEventListener("change", () => {
      state.selectedHistoryAdoptSourceId = elements.historyAdoptSourceSelect?.value || "";
    });
    elements.historyAdoptTargetSelect?.addEventListener("change", () => {
      state.selectedHistoryAdoptTargetId = elements.historyAdoptTargetSelect?.value || "";
    });

    elements.setupPlatform?.addEventListener("change", () => {
      syncPlatformHelp();
      maybeLoadRecommendedSshUser();
      maybeLoadRecommendedCommands();
      syncBmcFields();
      syncSshFields();
      renderQuantastorHaSection();
      syncStorageViewPlatformBindings();
      renderStorageViews();
      updateCreateButton();
      scheduleSudoersPreviewRefresh();
    });
    elements.setupVerifySsl?.addEventListener("change", () => {
      syncVerifySslHelp();
      syncTlsTrustStatus();
      syncApiSecretReentry();
    });
    elements.setupTlsCaBundlePath?.addEventListener("input", () => {
      syncVerifySslHelp();
      syncTlsTrustStatus();
      syncApiSecretReentry();
    });
    elements.setupTlsServerName?.addEventListener("input", () => {
      syncVerifySslHelp();
      syncTlsServerNameHelp();
      renderTlsServerNameSuggestions();
      syncTlsTrustStatus();
      syncApiSecretReentry();
    });
    [elements.setupSystemId, elements.setupApiKey, elements.setupApiPassword, elements.setupApiUser,
      elements.setupSshEnabled, elements.setupSshPassword, elements.setupSshSudoPassword,
      elements.setupBmcEnabled, elements.setupBmcPassword].forEach((field) => {
      field?.addEventListener("input", () => {
        syncApiSecretReentry();
      });
    });
    elements.setupTruenasHost?.addEventListener("input", () => {
      state.tlsInspection = null;
      renderTlsInspection();
      syncVerifySslHelp();
      syncApiSecretReentry();
    });
    // The platform is part of the API credential authority too.
    elements.setupPlatform?.addEventListener("change", () => {
      syncVerifySslHelp();
      syncApiSecretReentry();
    });
    elements.setupTlsServerNameSuggestions?.addEventListener("click", (event) => {
      const button = event.target instanceof Element ? event.target.closest("[data-tls-server-name]") : null;
      if (!button || !elements.setupTlsServerName) {
        return;
      }
      const draftBefore = setupDraftSnapshot();
      elements.setupTlsServerName.value = button.dataset.tlsServerName || "";
      recordSetupDraftChange(draftBefore);
      syncVerifySslHelp();
      syncTlsServerNameHelp();
      renderTlsServerNameSuggestions();
      syncTlsTrustStatus();
      syncApiSecretReentry();
    });
    elements.setupInspectTlsButton?.addEventListener("click", () => {
      void inspectTlsCertificate();
    });
    elements.setupTrustRemoteTlsButton?.addEventListener("click", () => {
      void trustRemoteTlsCertificate("replace");
    });
    elements.setupAddPinnedTlsButton?.addEventListener("click", () => {
      void trustRemoteTlsCertificate("add");
    });
    elements.setupTlsCaPickButton?.addEventListener("click", () => {
      elements.setupTlsCaFile?.click();
    });
    elements.setupTlsCaFile?.addEventListener("change", () => {
      const file = elements.setupTlsCaFile?.files?.[0] || null;
      if (elements.setupTlsCaFileLabel) {
        elements.setupTlsCaFileLabel.textContent = file ? file.name : "No file selected";
      }
    });
    elements.setupTlsImportCaButton?.addEventListener("click", () => {
      void importTlsBundle();
    });
    elements.setupProfile?.addEventListener("change", () => {
      state.selectedProfileId = elements.setupProfile?.value || "";
      // Drops a Current card or rear-group option once another layout is chosen (#952).
      renderProfileOptions();
      renderProfilePreview();
      renderProfileCatalog();
      renderProfileBuilder();
      renderStorageViews();
    });
    elements.setupBmcEnabled?.addEventListener("change", syncBmcFields);
    elements.setupBmcHost?.addEventListener("input", syncBmcFields);
    elements.setupHaEnabled?.addEventListener("change", () => {
      renderQuantastorHaSection();
      renderStorageViews();
    });
    elements.setupDiscoverHaNodesButton?.addEventListener("click", () => {
      void discoverQuantastorHaNodes();
    });
    document.querySelectorAll("[data-ha-node-system-id], [data-ha-node-label], [data-ha-node-host]").forEach((field) => {
      field.addEventListener("change", () => {
        syncHaNodesFromInputs({ rerenderStorageViews: true });
        renderQuantastorHaSection();
      });
    });
    elements.profileCatalog?.addEventListener("click", (event) => {
      const card = event.target.closest("[data-profile-id]");
      if (!card || !elements.setupProfile) {
        return;
      }
      const draftBefore = setupDraftSnapshot();
      state.selectedProfileId = card.dataset.profileId || "";
      elements.setupProfile.value = state.selectedProfileId;
      // Shows a card or rear-group pick as Current, or drops that option once
      // a chassis is picked (#952).
      renderProfileOptions();
      recordSetupDraftChange(draftBefore);
      renderProfilePreview();
      elements.profileCatalog.querySelectorAll("[data-profile-id]").forEach((profileCard) => {
        const selected = profileCard.dataset.profileId === state.selectedProfileId;
        profileCard.classList.toggle("is-selected", selected);
        profileCard.setAttribute("aria-pressed", String(selected));
      });
      renderProfileBuilder();
      renderStorageViews();
    });
    elements.profileBuilderLoadButton?.addEventListener("click", () => {
      loadProfileIntoBuilder();
    });
    elements.profileBuilderResetButton?.addEventListener("click", () => {
      resetProfileBuilder();
    });
    elements.profileBuilderSaveButton?.addEventListener("click", () => {
      void saveCustomProfile();
    });
    elements.profileBuilderDeleteButton?.addEventListener("click", () => {
      void deleteCustomProfile();
    });
    [
      elements.profileBuilderId,
      elements.profileBuilderLabel,
      elements.profileBuilderEyebrow,
      elements.profileBuilderSummary,
      elements.profileBuilderPanelTitle,
      elements.profileBuilderEdgeLabel,
      elements.profileBuilderFaceStyle,
      elements.profileBuilderLatchEdge,
      elements.profileBuilderBaySize,
      elements.profileBuilderRows,
      elements.profileBuilderColumns,
      elements.profileBuilderSlotCount,
      elements.profileBuilderRowGroups,
      elements.profileBuilderLayoutText,
    ].forEach((field) => {
      if (!field) {
        return;
      }
      const eventName = field.matches("select") ? "change" : "input";
      field.addEventListener(eventName, () => {
        state.profileBuilderRevision = (state.profileBuilderRevision || 0) + 1;
        retireAdminEditorControls({ builderOnly: true });
        renderProfileBuilder();
      });
    });
    elements.profileBuilderOrdering?.addEventListener("change", () => {
      state.profileBuilderRevision = (state.profileBuilderRevision || 0) + 1;
      retireAdminEditorControls({ builderOnly: true });
      if (!elements.profileBuilderOrdering || !elements.profileBuilderLayoutText) {
        renderProfileBuilder();
        return;
      }
      if (elements.profileBuilderOrdering.value === "custom-layout" && !elements.profileBuilderLayoutText.value.trim()) {
        const sourceProfile = currentBuilderSourceProfile();
        const previousDraft = readProfileBuilderDraft({ allowFallback: true });
        if (previousDraft) {
          previousDraft.ordering_preset = elements.profileBuilderOrdering.dataset.previousValue || "source-layout";
          const layoutResolution = resolveBuilderDraftLayout(previousDraft, sourceProfile);
          const fallbackRows = sourceProfile ? buildProfileRows(sourceProfile) : buildRectangularProfileLayout(1, 1, 1, "row-major-bottom");
          elements.profileBuilderLayoutText.value = serializeProfileLayoutText(
            layoutResolution.previewRows?.length ? layoutResolution.previewRows : fallbackRows,
            previousDraft.slot_number_base
          );
          state.profileBuilderFirstBay = previousDraft.slot_number_base;
        }
      }
      renderProfileBuilder();
    });
    elements.profileBuilderFirstBay?.addEventListener("change", () => {
      const typed = elements.profileBuilderFirstBay.value.trim();
      if (typed && Number.isInteger(Number(typed))) {
        state.profileBuilderRevision = (state.profileBuilderRevision || 0) + 1;
        retireAdminEditorControls({ builderOnly: true });
        const text = elements.profileBuilderLayoutText;
        text.value = shiftLayoutNumbers(text.value, Number(typed) - builderFirstBay());
        state.profileBuilderFirstBay = Number(typed);
        state.profileBuilderFirstBayTyped = true;
      }
      renderProfileBuilder();
    });
    elements.setupStorageViewAddButton?.addEventListener("click", () => {
      addStorageView(elements.setupStorageViewTemplate?.value || state.storageViewTemplates[0]?.id || "");
    });
    elements.setupStorageViewList?.addEventListener("click", (event) => {
      const button = event.target.closest("[data-storage-view-id]");
      if (!button) {
        return;
      }
      state.selectedStorageViewId = button.dataset.storageViewId || "";
      renderStorageViews();
    });
    elements.setupViewOrderList?.addEventListener("click", (event) => {
      const button = event.target.closest("[data-view-order-action]");
      if (!button) return;
      const direction = button.dataset.viewOrderAction === "up" ? -1 : 1;
      const entries = orderedAdminViewEntries(
        currentLiveEnclosures(),
        state.storageViews,
        state.viewOrder,
        currentAutomaticViewOrder() || [],
      );
      state.viewOrder = moveAdminViewOrder(
        entries,
        button.dataset.viewOrderKey || "",
        direction,
        state.viewOrder,
      );
      state.setupDirty = true;
      state.setupDraftRevision = (state.setupDraftRevision || 0) + 1;
      renderViewOrderEditor();
    });
    elements.setupViewOrderResetButton?.addEventListener("click", () => {
      state.viewOrder = [];
      state.setupDirty = true;
      state.setupDraftRevision = (state.setupDraftRevision || 0) + 1;
      renderViewOrderEditor();
    });
    elements.setupStorageViewCandidatesList?.addEventListener("click", (event) => {
      const button = event.target.closest("[data-storage-view-candidate-id]");
      if (!button) {
        return;
      }
      const candidate = state.storageViewCandidates.find((item) => item.candidate_id === button.dataset.storageViewCandidateId);
      if (!candidate) {
        return;
      }
      applyStorageViewCandidate(candidate);
    });
    elements.setupStorageViewCandidatesRefreshButton?.addEventListener("click", () => {
      void fetchStorageViewCandidates({ force: true });
    });
    elements.setupStorageViewCandidatesAddAllButton?.addEventListener("click", applyAllStorageViewCandidates);
    elements.setupStorageViewMoveUpButton?.addEventListener("click", () => {
      moveSelectedStorageView(-1);
    });
    elements.setupStorageViewMoveDownButton?.addEventListener("click", () => {
      moveSelectedStorageView(1);
    });
    elements.setupStorageViewDuplicateButton?.addEventListener("click", duplicateSelectedStorageView);
    elements.setupStorageViewRemoveButton?.addEventListener("click", deleteSelectedStorageView);
    [
      elements.setupStorageViewLabel,
      elements.setupStorageViewId,
      elements.setupStorageViewTemplateSelect,
      elements.setupStorageViewProfile,
      elements.setupStorageViewBindingMode,
      elements.setupStorageViewTargetSystem,
      elements.setupStorageViewOrder,
      elements.setupStorageViewEnabled,
      elements.setupStorageViewShowMain,
      elements.setupStorageViewCollapsed,
      elements.setupStorageViewEnclosureIds,
      elements.setupStorageViewPoolNames,
      elements.setupStorageViewSerials,
      elements.setupStorageViewPcieAddresses,
      elements.setupStorageViewDeviceNames,
      elements.setupStorageViewSlotLabels,
      elements.setupStorageViewSlotSizes,
    ].forEach((field) => {
      if (!field) {
        return;
      }
      field.addEventListener("change", () => {
        saveStorageViewEditorToState();
      });
    });
    elements.existingSystemSelect?.addEventListener("change", () => {
      state.selectedExistingSystemId = elements.existingSystemSelect?.value || "";
      renderExistingSystems();
    });
    elements.existingSystemDeleteButton?.addEventListener("click", () => {
      void deleteSelectedSystem();
    });
    elements.existingSystemResetButton?.addEventListener("click", async () => {
      if (await confirmDiscardSetupChanges(elements.existingSystemResetButton)) {
        resetSetupForm();
      }
    });
    const markSetupDraftChanged = (event) => {
      if (event.target?.closest?.("[data-runtime-behavior-key], .setup-preview-column")) {
        return;
      }
      state.setupDirty = true;
      state.setupDraftRevision = (state.setupDraftRevision || 0) + 1;
      retireAdminEditorControls();
    };
    elements.setupPanel?.addEventListener("input", markSetupDraftChanged);
    elements.setupPanel?.addEventListener("change", markSetupDraftChanged);
    elements.currentSystemsList?.addEventListener("click", async (event) => {
      const button = event.target.closest("[data-existing-system-id]");
      if (!button) {
        return;
      }
      const system = getSystemById(button.dataset.existingSystemId || "");
      if (!system) {
        return;
      }
      if (system.id !== state.loadedSystemId && !(await confirmDiscardSetupChanges(button))) {
        return;
      }
      state.selectedExistingSystemId = system.id;
      if (elements.existingSystemSelect) {
        elements.existingSystemSelect.value = system.id;
      }
      if (system.id !== state.loadedSystemId) {
        loadSystemIntoForm(system);
      }
      renderExistingSystems();
    });

    elements.setupSshEnabled?.addEventListener("change", () => {
      if (elements.setupSshEnabled?.checked && !state.sshKeys.length) {
        void loadSshKeys({ quiet: true });
      }
      if (elements.setupSshEnabled?.checked) {
        maybeLoadRecommendedCommands();
      }
      syncBmcFields();
      syncSshFields();
      scheduleSudoersPreviewRefresh();
    });
    for (const field of [elements.setupSshUser, elements.setupBootstrapHost, elements.setupSshHost,
      elements.setupSshPort, elements.setupTruenasHost, elements.setupPlatform]) {
      field?.addEventListener("input", () => {
        if (elements.setupBootstrapCleanup) elements.setupBootstrapCleanup.checked = false;
      });
    }
    elements.setupSshUser?.addEventListener("input", () => {
      state.sshUserEdited = true;
      state.sshUserAutoPlatform = null;
      scheduleSudoersPreviewRefresh();
    });
    elements.setupBootstrapEnabled?.addEventListener("change", () => {
      syncBootstrapFields();
      scheduleSudoersPreviewRefresh();
    });
    elements.setupBootstrapInstallSudo?.addEventListener("change", () => {
      syncBootstrapFields();
      scheduleSudoersPreviewRefresh();
    });
    elements.setupBootstrapAllowWrites?.addEventListener("change", () => {
      syncBootstrapFields();
      scheduleSudoersPreviewRefresh();
    });
    elements.setupSshCommands?.addEventListener("input", () => {
      state.sshCommandsAutoPlatform = null;
      syncPlatformSpecificSetupFields();
      scheduleSudoersPreviewRefresh();
    });
    elements.setupSshKeyMode?.addEventListener("change", syncKeyMode);
    elements.setupSshExistingKey?.addEventListener("change", () => {
      applySelectedKey();
      syncKeyHelp();
    });
    elements.setupRefreshKeysButton?.addEventListener("click", () => {
      void loadSshKeys();
    });
    elements.setupGenerateKeyButton?.addEventListener("click", () => {
      void generateSshKey();
    });
    elements.setupPreflightButton?.addEventListener("click", () => void bootstrapServiceAccount(true));
    elements.setupBootstrapButton?.addEventListener("click", () => {
      void bootstrapServiceAccount();
    });
    elements.setupEsxiHostPrepPickButton?.addEventListener("click", () => {
      elements.setupEsxiHostPrepFile?.click();
    });
    elements.setupEsxiHostPrepFile?.addEventListener("change", () => {
      const file = elements.setupEsxiHostPrepFile?.files?.[0] || null;
      if (elements.setupEsxiHostPrepFileLabel) {
        elements.setupEsxiHostPrepFileLabel.textContent = file ? file.name : "No file selected";
      }
    });
    elements.setupEsxiHostPrepPackageSelect?.addEventListener("change", () => {
      state.selectedEsxiHostPrepToken = elements.setupEsxiHostPrepPackageSelect?.value || "";
      if (elements.setupEsxiHostPrepDetail) {
        elements.setupEsxiHostPrepDetail.textContent = describeStagedPackage(getSelectedEsxiHostPrepPackage());
      }
    });
    elements.setupEsxiHostPrepUploadButton?.addEventListener("click", () => {
      void uploadEsxiHostPrepPackage();
    });
    elements.setupEsxiHostPrepInstallButton?.addEventListener("click", () => {
      void installEsxiHostPrepPackage();
    });
    elements.setupGenerateKeyName?.addEventListener("input", syncKeyHelp);
    elements.setupSshKeyPath?.addEventListener("input", syncKeyHelp);
    elements.setupTruenasHost?.addEventListener("change", () => {
      clearTlsInspection();
      syncTlsServerNameHelp();
      renderTlsServerNameSuggestions();
      syncTlsTrustStatus();
      syncApiSecretReentry();
      renderTlsInspection();
      const suggestedHost = suggestedConnectionHost();
      if (elements.setupSshEnabled?.checked && elements.setupSshHost && !elements.setupSshHost.value.trim()) {
        elements.setupSshHost.value = suggestedHost;
      }
      if (elements.setupSshEnabled?.checked && elements.setupBootstrapHost) {
        syncBootstrapHost(suggestedHost);
      }
      if (elements.setupSshHostBmcWarning) {
        syncSshHostBmcWarning();
      }
      offerKeyName();
      syncKeyHelp();
    });
    const handleSshHostEdit = () => {
      if (elements.setupSshEnabled?.checked && elements.setupBootstrapHost) {
        syncBootstrapHost();
      }
      if (elements.setupSshHostBmcWarning) {
        syncSshHostBmcWarning();
      }
    };
    elements.setupSshHost?.addEventListener("input", handleSshHostEdit);
    elements.setupSshHost?.addEventListener("change", handleSshHostEdit);
    elements.setupBootstrapHost?.addEventListener("input", () => {
      autoBootstrapHosts.delete(elements.setupBootstrapHost);
    });
    [elements.setupSystemLabel, elements.setupSystemId].forEach((field) => {
      field?.addEventListener("input", () => {
        offerKeyName();
        syncKeyHelp();
        updateCreateButton();
        renderExistingSystems();
      });
    });
    elements.setupSystemId?.addEventListener("input", () => {
      if (!state.loadedSystemId) return;
      // Its shelves and drives leave with the loaded ID and come back with it (#2002).
      if (isEditingLoadedSystem() && state.liveEnclosuresSystemId !== state.loadedSystemId) {
        void fetchLiveEnclosures({ quiet: true });
      }
      renderStorageViews();
    });
    elements.setupLoadRecommendedButton?.addEventListener("click", () => {
      const draftBefore = setupDraftSnapshot();
      maybeLoadRecommendedCommands(true);
      recordSetupDraftChange(draftBefore);
    });
    elements.setupCreateButton?.addEventListener("click", () => {
      void createSystem();
    });
    elements.setupCreateDemoButton?.addEventListener("click", () => {
      void createDemoSystem();
    });
  }

  if (elements.backupExportStopToggle) {
    elements.backupExportStopToggle.checked = Boolean(state.backupDefaults.stop_services);
  }
  if (elements.backupExportRestartToggle) {
    elements.backupExportRestartToggle.checked = Boolean(state.backupDefaults.restart_services);
  }
  if (elements.backupImportStopToggle) {
    elements.backupImportStopToggle.checked = Boolean(state.backupDefaults.import_stop_services);
  }
  if (elements.backupImportRestartToggle) {
    elements.backupImportRestartToggle.checked = Boolean(state.backupDefaults.import_restart_services);
  }
  if (elements.backupPackaging) {
    elements.backupPackaging.value = state.backupDefaults.packaging || "tar.zst";
    if (elements.backupPackaging.value !== "7z") {
      state.backupLastPlainPackaging = elements.backupPackaging.value;
    }
  }
  if (elements.debugPackaging) {
    elements.debugPackaging.value = state.backupDefaults.debug_packaging || "tar.zst";
    if (elements.debugPackaging.value !== "7z") {
      state.debugLastPlainPackaging = elements.debugPackaging.value;
    }
  }
  if (elements.debugScrubSecretsToggle) {
    elements.debugScrubSecretsToggle.checked = state.backupDefaults.debug_scrub_secrets !== false;
  }
  if (elements.debugScrubIdentifiersToggle) {
    elements.debugScrubIdentifiersToggle.checked = state.backupDefaults.debug_scrub_disk_identifiers !== false;
  }
  if (elements.debugExportStopToggle) {
    elements.debugExportStopToggle.checked = Boolean(state.backupDefaults.debug_stop_services);
  }
  if (elements.debugExportRestartToggle) {
    elements.debugExportRestartToggle.checked = Boolean(state.backupDefaults.debug_restart_services);
  }
  if (elements.setupPlatform) {
    elements.setupPlatform.value = "core";
  }
  if (elements.setupSshKeyMode) {
    elements.setupSshKeyMode.value = defaultKeyMode();
  }
  if (elements.setupSshKeyPath && !state.sshKeys.length) {
    elements.setupSshKeyPath.value = "";
  }
  if (elements.setupGenerateKeyName) {
    elements.setupGenerateKeyName.value = state.offeredKeyName = suggestedKeyName();
  }
  if (elements.setupBootstrapUser && !elements.setupBootstrapUser.value.trim()) {
    elements.setupBootstrapUser.value = "root";
  }
  if (elements.setupBootstrapInstallSudo) {
    elements.setupBootstrapInstallSudo.checked = true;
  }
  if (elements.setupBootstrapEnabled) {
    elements.setupBootstrapEnabled.checked = false;
  }
  if (elements.profileBuilderFaceStyle) {
    elements.profileBuilderFaceStyle.value = "front-drive";
  }
  if (elements.profileBuilderLatchEdge) {
    elements.profileBuilderLatchEdge.value = "bottom";
  }
  if (elements.profileBuilderRows) {
    elements.profileBuilderRows.value = "1";
  }
  if (elements.profileBuilderColumns) {
    elements.profileBuilderColumns.value = "1";
  }
  if (elements.profileBuilderSlotCount) {
    elements.profileBuilderSlotCount.value = "1";
  }
  if (elements.profileBuilderOrdering) {
    elements.profileBuilderOrdering.value = "source-layout";
  }
  if (elements.profileBuilderLayoutText) {
    elements.profileBuilderLayoutText.value = "";
  }

  // Backups library (#398): its own module, given this page's request and
  // restore-wording helpers so it reports errors and confirms restores the
  // same way the upload path does.
  const backupLibrary = window.AdminBackupLibrary?.createBackupLibrary({
    document,
    elements: {
      root: document.getElementById("backup-library"),
      heading: document.getElementById("backup-library-heading"),
      status: document.getElementById("backup-library-status"),
      policies: document.getElementById("backup-library-policies"),
      targets: document.getElementById("backup-library-targets"),
      storage: document.getElementById("backup-library-storage"),
      artifacts: document.getElementById("backup-library-artifacts"),
      dialog: document.getElementById("backup-library-dialog"),
      refreshButton: document.getElementById("backup-library-refresh-button"),
      cleanupButton: document.getElementById("backup-library-cleanup-button"),
      editButton: document.getElementById("backup-library-edit-button"),
    },
    fetchJson,
    fetchBackupRestore,
    describeBackupRestoreFailure,
    formatBytes,
    formatLocalTimestamp,
    setBanner,
    confirm: (message, options = {}) => confirmActionDialog(options.title || "Confirm action", message, options.confirmLabel || "Continue", options.fallbackFocus || null),
    describeBackupContents: (payload) => describeBackupContents(importedBackupGroupKeys(payload)),
    encodeUtf8Base64,
    describeBackupRestoreConfirmation,
    describeMaintenanceOutcome,
    renderMaintenanceResult,
    refreshAdminState: (options = {}) => refreshState({ ...options, quiet: true }),
    restoreWithoutDocker: () => state.restoreWithoutDocker,
    isStopped: () => state.sessionStopped,
    isVisible: () => state.currentAdminView === "backups" && document.visibilityState !== "hidden",
    setTimeout: (callback, ms) => window.setTimeout(callback, ms),
  }) || null;
  backupLibrary?.bind();

  elements.bmcBays = window.setupBmcBays?.({
    elements, state, isEditingLoadedSystem, getSystemById, currentPinnedProfile,
    collectSetupPayload, captureAdminEditorOperation, fetchJson,
  });
  bindEvents();
  renderAll({ trackSetupDraft: false });
  void loadOrphanedHistory({ quiet: true });
  maybeLoadRecommendedCommands();
  startCountdownTimer();
  if (state.currentAdminView === "backups") {
    void backupLibrary?.load();
  }
})();
