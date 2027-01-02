(function () {
  // The pure SMART value formatters are defined in app_smart_formatters.js,
  // which the page loads before this script.
  const {
    smartDiskId, mergeSmartReading, diskHealthView, collectSmart,
    ANNUALIZED_MIN_POWER_ON_HOURS, smartFieldNotRead, smartNotReadOr, formatTemperatureValue,
    formatSmartTestOverview, formatLastSmartTestValue, formatPowerOnValue, formatPowerCycleValue, formatPowerOnResetsValue,
    formatSectorSizeValue, formatRotationValue, formatFormFactorValue, formatBooleanFlagValue, formatCacheFlagValue,
    formatReadCacheValue, formatWritebackCacheValue, formatTrimSupportedValue, formatHexIdentifier,
    formatTransportValue, formatLogicalUnitIdValue, formatSasAddressValue, formatMetricBytes, formatOptionalCount,
    formatEnduranceValue, formatAvailableSpareValue, formatBytesValue, formatBytesWrittenValue, formatBytesReadValue,
    computeAnnualizedBytes, formatAnnualizedReadValue, formatAnnualizedWriteValue, formatEstimatedRemainingWriteValue,
    formatReadCommandsValue, formatWriteCommandsValue, formatReadErrorCountValue, formatWriteErrorCountValue,
    readErrorCountLabel, writeErrorCountLabel, formatMediaErrorsValue, formatPredictiveErrorsValue,
    formatNonMediumErrorsValue, formatUnsafeShutdownsValue, formatHardwareResetsValue, formatInterfaceCrcErrorsValue,
    formatSmartHealthStatusValue, nullableMetricNumber,
    formatAttachedSasAddressValue, formatLinkRateValue, formatNamespaceNguidValue, formatNamespaceEui64Value,
    formatFirmwareValue, formatProtocolVersionValue, formatWarningTemperatureValue, formatCriticalTemperatureValue,
    appendSmartTooltipMetrics,
  } = window.AppSmartFormatters;
  // Pure History sorting, windowing, counter-summary, rate and chart-geometry helpers
  // are defined in app_history_view_helpers.js, loaded before this script.
  const {
    historyEventTypeLabel, formatHistoryScalar, formatHistoryMetricValue, sampleTimestampMs,
    sortHistorySamplesAscending, formatHistoryWindowLabel, formatHistoryWindowDescription,
    historyWindowCutoffMs, filterHistorySamplesToWindow, sortHistoryEventsDescending,
    filterHistoryEventsToWindow, collectHistoryTimestamps, isHistoryCounterScaleDiscontinuity,
    hasHistoryCounterScaleDiscontinuity, summarizeHistoryCounterChanges, computeHistoryCounterAverage,
    formatHistoryWindowDelta, formatHistoryAverage, formatHistoryRateValue, historyMetricCard,
    buildHistorySummary, buildHistoryChartScale, buildHistoryRateSamples, buildHistoryChartPoints,
    buildHistoryPointHoverMarkup, normalizePersistedHistoryWindowHours,
  } = window.createHistoryViewHelpers({ formatMetricBytes, nullableMetricNumber, escapeHtml, formatTimestamp });
  const bootstrap = window.APP_BOOTSTRAP || {};
  const supportedRefreshIntervals = [15, 30, 60, 300];
  const bootstrapRefreshInterval = Number(bootstrap.refreshIntervalSeconds) > 0 ? Number(bootstrap.refreshIntervalSeconds) : 30;
  const refreshIntervalOptions = refreshIntervalOptionsFor(bootstrapRefreshInterval);
  const refreshTiming = bootstrap.refreshTiming || {};
  const SMART_BATCH_REQUEST_MAX_CONCURRENCY = Math.max(1, Number(bootstrap.smartBatchMaxConcurrency) || 12);
  const SMART_PREFETCH_DELAY_MS = Math.max(1, Number(bootstrap.smartPrefetchDelayMs) || 120);
  const SMART_PREFETCH_STRATEGY = ["auto", "single", "chunked"].includes(String(bootstrap.smartPrefetchStrategy || "").toLowerCase())
    ? String(bootstrap.smartPrefetchStrategy).toLowerCase()
    : "auto";
  const SMART_PREFETCH_SINGLE_THRESHOLD = Math.max(1, Number(bootstrap.smartPrefetchSingleThreshold) || 128);
  const SMART_PREFETCH_CHUNK_SIZE = Math.max(1, Number(bootstrap.smartPrefetchChunkSize) || 24);
  // Bounded retries of a read answered "still refreshing" (#1144); see retryBusyRead.
  const BUSY_READ_RETRY_LIMIT = 3;
  const BUSY_READ_RETRY_MAX_DELAY_MS = 10000;
  const SMART_BUSY_PAUSE_MS = 60000;
  const STORAGE_VIEW_SMART_READS = 3;
  const SMART_PREFETCH_BATCH_CONCURRENCY = Math.max(1, Number(bootstrap.smartPrefetchBatchConcurrency) || 2);
  // A SMART summary read that has not answered by this deadline is aborted and
  // releases its bay (#1161). Storage Fabric uses the same deadline
  // (sas_fabric_view.js); tests/js/smart_summary_deadline.test.js keeps them equal.
  const SMART_SUMMARY_REQUEST_TIMEOUT_MS = 15000;
  // A cold batch can need several rounds of disk reads, unlike a single bay.
  const SMART_BATCH_REQUEST_TIMEOUT_MS = 60000;

  const SNAPSHOT_CACHE_TTL_SECONDS = positiveSeconds(refreshTiming.snapshotCacheTtlSeconds, 10);
  const SOURCE_BUNDLE_CACHE_TTL_SECONDS = positiveSeconds(refreshTiming.sourceBundleCacheTtlSeconds, 60);
  const SMART_CACHE_TTL_SECONDS = positiveSeconds(refreshTiming.smartCacheTtlSeconds, 300);
  const SG_SES_DEVICE_CACHE_TTL_SECONDS = positiveSeconds(refreshTiming.sgSesDeviceCacheTtlSeconds, 300);
  const HISTORY_STATUS_CACHE_TTL_SECONDS = positiveSeconds(refreshTiming.historyStatusCacheTtlSeconds, 15);
  const SMART_SUMMARY_CACHE_TTL_MS = SMART_CACHE_TTL_SECONDS * 1000;
  const HISTORY_STATUS_CACHE_TTL_MS = HISTORY_STATUS_CACHE_TTL_SECONDS * 1000;
  const HISTORY_PAYLOAD_CACHE_TTL_MS = HISTORY_STATUS_CACHE_TTL_MS;
  const HISTORY_PAYLOAD_CACHE_MAX_ENTRIES = 64;
  const DEFAULT_HISTORY_TIMEFRAME_HOURS = 24;
  const HEATMAP_DEFAULT_METRIC = "attention_score";
  const HEATMAP_HISTORY_METRIC_IDS = new Set(["read_rate", "write_rate"]);
  const HEATMAP_MIN_SCALE_SENSITIVITY = 0.5;
  const HEATMAP_MAX_SCALE_SENSITIVITY = 2;
  const HEATMAP_DEFAULT_SCALE_SENSITIVITY = 1;
  const HEATMAP_HISTORY_MODE_CURRENT = "current";
  const HEATMAP_HISTORY_MODE_TIMELINE = "timeline";
  const heatmapSampleCache = new WeakMap();
  const HISTORY_UI_STORAGE_KEY = "truenas-jbod-ui.history-ui.v1";
  const SES_SWAP_TITLE =
    "Reseated or replaced: the enclosure saw a disk removed and inserted in this bay since its swap flag was last cleared. It does not record when.";
  const EXPORT_UI_STORAGE_KEY = "truenas-jbod-ui.export-ui.v1";
  const snapshotMode = Boolean(bootstrap.snapshotMode);
  const preloadedSasFabric = snapshotMode ? (bootstrap.preloadedSasFabric || null) : null;
  const UI_PERF_ENABLED = Boolean(bootstrap.uiPerfEnabled) && !snapshotMode;
  const UI_PERF_HISTORY_LIMIT = 6;

  function positiveSeconds(value, fallbackSeconds) {
    const numeric = Number(value);
    return Number.isFinite(numeric) && numeric > 0 ? numeric : fallbackSeconds;
  }

  // The admin settings accept any interval; the dropdown lists the common
  // ones and adds the configured value so it is used and visible as chosen.
  function refreshIntervalOptionsFor(configuredSeconds) {
    const seconds = Number(configuredSeconds);
    if (!Number.isFinite(seconds) || seconds <= 0 || supportedRefreshIntervals.includes(seconds)) {
      return [...supportedRefreshIntervals];
    }
    return [...supportedRefreshIntervals, seconds].sort((left, right) => left - right);
  }

  const persistedHistoryUi = snapshotMode ? null : loadStoredJson(HISTORY_UI_STORAGE_KEY);
  const persistedExportUi = snapshotMode ? null : loadStoredJson(EXPORT_UI_STORAGE_KEY);
  const initialHistoryWindowHours = bootstrap.initialHistoryTimeframeHours === null
    ? null
    : Number(bootstrap.initialHistoryTimeframeHours) || DEFAULT_HISTORY_TIMEFRAME_HOURS;
  const restoredHistoryWindowHours = snapshotMode
    ? initialHistoryWindowHours
    : normalizePersistedHistoryWindowHours(
        persistedHistoryUi?.timeframeHours,
        initialHistoryWindowHours
      );
  const restoredHistoryIoChartMode = snapshotMode
    ? (bootstrap.initialHistoryIoChartMode === "average" ? "average" : "total")
    : normalizePersistedIoChartMode(persistedHistoryUi?.ioChartMode);
  const demoSystems = snapshotMode && bootstrap.preloadedDemoSystems
    ? new Map([[bootstrap.snapshot.selected_system_id, bootstrap], ...Object.entries(bootstrap.preloadedDemoSystems)])
    : null;
  const preloadedHistoryBySlot = bootstrap.preloadedHistoryBySlot || {};
  const preloadedSmartSummariesBySlot = bootstrap.preloadedSmartSummariesBySlot || {};
  const preloadedSnapshotsByEnclosure = bootstrap.preloadedSnapshotsByEnclosure || {};
  const preloadedSnapshotSmartSummaries = bootstrap.preloadedSnapshotSmartSummaries || {};
  const preloadedStorageViewSmartSummaries = bootstrap.preloadedStorageViewSmartSummaries || {};
  const preloadedHistorySummary = bootstrap.preloadedHistorySummary || { counts: {}, collector: {} };
  const snapshotHistoryAvailable = Boolean(bootstrap.historyConfigured);
  const initialSelection = resolveInitialSnapshotSelection(
    bootstrap,
    snapshotMode,
    window.location.search
  );
  const initialSelectedSlot = initialSelection.selectedSlot;
  const initialStorageViewId = initialSelection.storageViewId;
  const state = {
    snapshotMode,
    writePolicy: normalizeWritePolicy(bootstrap.writePolicy),
    writeAuthorization: null,
    writeAuthPending: false,
    writeAuthRequestToken: 0,
    snapshotExportMeta: bootstrap.snapshotExportMeta || null,
    snapshot: bootstrap.snapshot || { slots: [], systems: [], enclosures: [] },
    storageViewsRuntime: bootstrap.storageViewsRuntime || { system_id: bootstrap.snapshot?.selected_system_id || null, views: [] },
    selectedStorageViewRuntimeId: initialStorageViewId,
    storageViewsRuntimeLoading: false,
    storageViewsOutdated: false,
    mappingReadback: null,
    mappingFocus: null,
    layoutRows: bootstrap.layoutRows || [],
    selectedSlot: initialSelectedSlot,
    pendingInitialScroll: initialSelectedSlot !== null,
    hoveredSlot: null,
    selectedSystemId: bootstrap.snapshot?.selected_system_id || null,
    selectedEnclosureId: bootstrap.snapshot?.selected_enclosure_id || null,
    enclosureAliasEditorOpen: false,
    enclosureAliasEditorScopeKey: null,
    enclosureAliasEditorGeneration: 0,
    mappingFormScopeKey: null,
    mappingFormValuesKey: null,
    mappingFormBaseRevision: null,
    mappingFormDirty: false,
    snapshotReuseCache: {},
    search: "",
    autoRefresh: snapshotMode ? false : true,
    refreshIntervalSeconds: bootstrapRefreshInterval,
    appUpdated: false,
    detailSmartExpanded: false,
    timerId: null,
    timerScheduledAt: 0,
    timerDueAt: 0,
    timerDelayMs: 0,
    timingTickId: null,
    timingVisibilityListenerBound: false,
    identifyVerifyTimerId: null,
    diskInventorySync: { inFlight: false },
    refreshesInFlight: 0,
    latestRefreshToken: 0,
    storageViewsRuntimeRequestToken: 0,
    pendingDefaultSelection: false,
    snapshotExportSourceGeneration: 0,
    smartSummaries: {},
    preloadedSmartSummariesBySlot,
    preloadedSnapshotsByEnclosure,
    preloadedSnapshotSmartSummaries,
    preloadedStorageViewSmartSummaries,
    smartSummaryGeneration: 0,
    smartReadController: new AbortController(),
    detailSmartRetry: null,
    smartPrefetchToken: 0,
    smartPrefetchTimerId: null,
    smartPrefetchRunning: false,
    smartPrefetchScopeKey: null,
    export: {
      redactSensitive: Boolean(persistedExportUi?.redactSensitive),
      packaging: normalizePersistedPackaging(persistedExportUi?.packaging),
      allowOversize: Boolean(persistedExportUi?.allowOversize),
      includeLiveEnclosures: false,
      enclosureSelectionExpanded: false,
      selectedEnclosureIds: [],
      includeStorageViews: false,
      viewSelectionExpanded: false,
      selectedStorageViewIds: [],
      running: false,
      downloadController: null,
      downloadRetryAtMs: 0,
      dialogGeneration: 0,
      estimate: {
        loading: false,
        error: null,
        data: null,
        retryNote: null,
        retryAtMs: 0,
        requestToken: 0,
      },
    },
    history: {
      configured: snapshotMode ? snapshotHistoryAvailable : Boolean(bootstrap.historyConfigured),
      checked: snapshotMode,
      available: snapshotMode ? snapshotHistoryAvailable : false,
      loading: false,
      statusFetchedAt: snapshotMode ? Date.now() : 0,
      statusRefreshPromise: null,
      detail: null,
      counts: snapshotMode ? (preloadedHistorySummary.counts || {}) : {},
      collector: snapshotMode ? (preloadedHistorySummary.collector || {}) : {},
      panelOpen: snapshotMode ? Boolean(bootstrap.initialHistoryPanelOpen) : false,
      timeframeHours: restoredHistoryWindowHours,
      ioChartMode: restoredHistoryIoChartMode,
      panelLoading: false,
      panelError: null,
      panelFreshness: null,
      panelRequestToken: 0,
      generation: 0,
      inFlight: {},
      statusGenerationMarker: null,
      slotCache: preloadedHistoryBySlot,
    },
    uiPerf: {
      enabled: UI_PERF_ENABLED,
      runCounter: 0,
      currentRun: null,
      recentRuns: [],
    },
    platformDetails: {
      open: false,
      expandedSections: {},
    },
    heatmap: {
      enabled: false,
      metric: HEATMAP_DEFAULT_METRIC,
      timeframeHours: Number.isFinite(Number(restoredHistoryWindowHours))
        ? Number(restoredHistoryWindowHours)
        : DEFAULT_HISTORY_TIMEFRAME_HOURS,
      historyMode: HEATMAP_HISTORY_MODE_CURRENT,
      playbackIndex: null,
      overlayFrameId: null,
      timelineCacheKey: null,
      timelineCache: [],
      sensitivity: HEATMAP_DEFAULT_SCALE_SENSITIVITY,
      histories: {},
      loading: false,
      error: null,
      scopeKey: null,
      pendingScopeKey: null,
      fetchedAt: 0,
      generation: 0,
      freshness: "unavailable",
      requestToken: 0,
    },
    sasFabric: {
      open: false,
      loading: false,
      error: null,
      data: preloadedSasFabric,
      scopeKey: null,
      pendingScopeKey: null,
      selectedTraceId: null,
      selectedNodeId: null,
      selectionCleared: false,
      expandedSlotLists: {},
      requestToken: 0,
    },
  };

  const grid = document.getElementById("slot-grid");
  const enclosureFace = document.querySelector(".enclosure-face");
  const headerEyebrow = document.getElementById("header-eyebrow");
  const headerSummary = document.getElementById("header-summary");
  const enclosurePanelTitle = document.getElementById("enclosure-panel-title");
  const enclosureAliasEditButton = document.getElementById("enclosure-alias-edit-button");
  const enclosureAliasForm = document.getElementById("enclosure-alias-form");
  const enclosureAliasInput = document.getElementById("enclosure-alias-input");
  const enclosureAliasClear = document.getElementById("enclosure-alias-clear");
  const enclosureAliasCancel = document.getElementById("enclosure-alias-cancel");
  const enclosureAliasRawHint = document.getElementById("enclosure-alias-raw-hint");
  const enclosureEdgeLabel = document.getElementById("enclosure-edge-label");
  const platformDetailsToggleButton = document.getElementById("platform-details-toggle-button");
  const platformDetailsPanel = document.getElementById("platform-details-panel");
  const platformDetailsTitle = document.getElementById("platform-details-title");
  const platformDetailsSummary = document.getElementById("platform-details-summary");
  const platformDetailsSections = document.getElementById("platform-details-sections");
  const heatmapToggleButton = document.getElementById("heatmap-toggle-button");
  const heatmapControls = document.getElementById("heatmap-controls");
  const heatmapMetricField = document.getElementById("heatmap-metric-field");
  const heatmapMetricSelect = document.getElementById("heatmap-metric-select");
  const heatmapTimeframeField = document.getElementById("heatmap-timeframe-field");
  const heatmapTimeframeSelect = document.getElementById("heatmap-timeframe-select");
  const heatmapPlaybackField = document.getElementById("heatmap-playback-field");
  const heatmapPlaybackSelect = document.getElementById("heatmap-playback-select");
  const heatmapScrubField = document.getElementById("heatmap-scrub-field");
  const heatmapScrubSlider = document.getElementById("heatmap-scrub-slider");
  const heatmapScrubValue = document.getElementById("heatmap-scrub-value");
  const heatmapScaleSlider = document.getElementById("heatmap-scale-slider");
  const heatmapScaleField = heatmapScaleSlider?.closest(".heatmap-scale-field") || null;
  const heatmapScaleValue = document.getElementById("heatmap-scale-value");
  const heatmapLegend = document.getElementById("heatmap-legend");
  const heatmapLegendMin = document.getElementById("heatmap-legend-min");
  const heatmapLegendMax = document.getElementById("heatmap-legend-max");
  const heatmapLegendStatus = document.getElementById("heatmap-legend-status");
  const heatmapLegendBands = document.getElementById("heatmap-legend-bands");
  const heatmapLegendSource = document.getElementById("heatmap-legend-source");
  const heatmapMetricContext = document.getElementById("heatmap-metric-context");
  const sasFabricToggleButton = document.getElementById("sas-fabric-toggle-button");
  const sasFabricViewLink = document.getElementById("sas-fabric-view-link");
  const sasFabricPanel = document.getElementById("sas-fabric-panel");
  const sasFabricShowAllButton = document.getElementById("sas-fabric-show-all-button");
  const sasFabricRefreshButton = document.getElementById("sas-fabric-refresh-button");
  const sasFabricSummary = document.getElementById("sas-fabric-summary");
  const sasFabricStatus = document.getElementById("sas-fabric-status");
  const sasFabricLanes = document.getElementById("sas-fabric-lanes");
  const sasFabricInspectorTitle = document.getElementById("sas-fabric-inspector-title");
  const sasFabricInspectorBody = document.getElementById("sas-fabric-inspector-body");
  const chassisShell = document.getElementById("chassis-shell");
  const slotScrollHint = document.getElementById("slot-scroll-hint");
  const slotTooltipEl = document.getElementById("slot-tooltip");
  const detailEmpty = document.getElementById("detail-empty");
  const detailContent = document.getElementById("detail-content");
  const detailSecondary = document.getElementById("detail-secondary");
  const detailLedControls = document.getElementById("detail-led-controls");
  const detailLightNotice = document.getElementById("detail-light-notice");
  const diskInventorySyncControls = document.getElementById("disk-inventory-sync-controls");
  const searchClearButton = document.getElementById("search-clear");
  const searchSummary = document.getElementById("search-summary");
  // Reassigned when a refreshed release note gains its release link.
  let appVersionNote = document.getElementById("app-version-note");
  const detailSlotTitle = document.getElementById("detail-slot-title");
  const detailStatePill = document.getElementById("detail-state-pill");
  const detailKvGrid = document.getElementById("detail-kv-grid");
  const detailSmartNote = document.getElementById("detail-smart-note");
  const topologyContext = document.getElementById("topology-context");
  const multipathContext = document.getElementById("multipath-context");
  const openPathPills = new Set();
  multipathContext?.addEventListener("click", (event) => {
    const pill = event.target.closest("[data-path-pill]");
    if (!pill) return;
    const key = pill.dataset.pathPill;
    openPathPills[openPathPills.has(key) ? "delete" : "add"](key);
    pill.setAttribute("aria-expanded", openPathPills.has(key));
  });
  const secondaryContextTitle = document.getElementById("secondary-context-title");
  const warningList = document.getElementById("warning-list");
  const searchBox = document.getElementById("search-box");
  const refreshButton = document.getElementById("refresh-button");
  const autoRefreshToggle = document.getElementById("auto-refresh-toggle");
  const refreshIntervalSelect = document.getElementById("refresh-interval-select");
  const autoRefreshField = document.getElementById("auto-refresh-field");
  const refreshIntervalField = document.getElementById("refresh-interval-field");
  const inventoryEvidenceDisclosure = document.getElementById("inventory-evidence-disclosure");
  const refreshTimingStrip = document.getElementById("refresh-timing-strip");
  const refreshCountdownLabel = document.getElementById("refresh-countdown-label");
  const refreshCountdownBar = document.getElementById("refresh-countdown-bar");
  const systemSelect = document.getElementById("system-select");
  const enclosureSelect = document.getElementById("enclosure-select");
  const systemSelectStatic = document.getElementById("system-select-static");
  const enclosureSelectStatic = document.getElementById("enclosure-select-static");
  const lastUpdated = document.getElementById("last-updated");
  const timezoneLabel = document.getElementById("timezone-label");
  const snapshotGeneratedValue = document.getElementById("snapshot-generated-value");
  const snapshotGeneratedNote = document.getElementById("snapshot-generated-note");
  const snapshotBannerCaptured = document.getElementById("snapshot-banner-captured");
  const snapshotStatusChip = document.getElementById("snapshot-status-chip");
  const apiStatusChip = document.getElementById("api-status-chip");
  const sshStatusChip = document.getElementById("ssh-status-chip");
  const historyStatusChip = document.getElementById("history-status-chip");
  const cacheTimingChips = document.getElementById("cache-timing-chips");
  const statusText = document.getElementById("status-text");
  const writePolicyNotice = document.getElementById("write-policy-notice");
  const upgradeNotice = document.getElementById("upgrade-notice");
  const upgradeNoticeDismiss = document.getElementById("upgrade-notice-dismiss");
  const upgradeNoticeText = document.getElementById("upgrade-notice-text");
  const readUiAuthPanel = document.getElementById("read-ui-auth-panel");
  const readUiAuthForm = document.getElementById("read-ui-auth-form");
  const readUiAuthUsername = document.getElementById("read-ui-auth-username");
  const readUiAuthPassword = document.getElementById("read-ui-auth-password");
  const readUiAuthSubmit = document.getElementById("read-ui-auth-submit");
  const readUiAuthSignOut = document.getElementById("read-ui-auth-sign-out");
  const readUiAuthStatus = document.getElementById("read-ui-auth-status");
  const summaryDiskCount = document.getElementById("summary-disk-count");
  const summaryPoolCount = document.getElementById("summary-pool-count");
  const summaryEnclosureCount = document.getElementById("summary-enclosure-count");
  const summaryEnclosureSource = document.getElementById("summary-enclosure-source");
  const summaryMappedSlotCount = document.getElementById("summary-mapped-slot-count");
  const summaryManualMappingCount = document.getElementById("summary-manual-mapping-count");
  const summarySshSlotHintCount = document.getElementById("summary-ssh-slot-hint-count");
  const mappingHealthSummary = document.getElementById("mapping-health-summary");
  const mappingHealthEvidence = document.getElementById("mapping-health-evidence");
  const capabilitiesPanel = document.getElementById("capabilities-panel");
  const capabilitiesGrid = document.getElementById("capabilities-grid");
  const mappingForm = document.getElementById("mapping-form");
  const clearMappingButton = document.getElementById("clear-mapping-button");
  const prefillMappingButton = document.getElementById("prefill-mapping-button");
  const exportMappingsButton = document.getElementById("export-mappings-button");
  const importMappingsButton = document.getElementById("import-mappings-button");
  const mappingImportFile = document.getElementById("mapping-import-file");
  const mappingImportUnavailable = document.getElementById("mapping-import-unavailable");
  const mappingEmpty = document.getElementById("mapping-empty");
  const exportSnapshotButton = document.getElementById("export-snapshot-button");
  const exportSnapshotDialog = document.getElementById("export-snapshot-dialog");
  const exportRedactToggle = document.getElementById("export-redact-toggle");
  const exportPackagingSelect = document.getElementById("export-packaging-select");
  const exportAllowOversizeToggle = document.getElementById("export-allow-oversize-toggle");
  const exportIncludeEnclosuresToggle = document.getElementById("export-include-enclosures-toggle");
  const exportEnclosureSelection = document.getElementById("export-enclosure-selection");
  const exportIncludeViewsToggle = document.getElementById("export-include-views-toggle");
  const exportViewSelection = document.getElementById("export-view-selection");
  const exportSnapshotConfirm = document.getElementById("export-snapshot-confirm");
  const exportEstimateRetry = document.getElementById("export-estimate-retry");
  const exportSnapshotCancel = document.getElementById("export-snapshot-cancel");
  const confirmActionDialogEl = document.getElementById("confirm-action-dialog");
  const confirmActionTitle = document.getElementById("confirm-action-title");
  const confirmActionMessage = document.getElementById("confirm-action-message");
  const confirmActionConfirm = document.getElementById("confirm-action-confirm");
  const confirmActionCancel = document.getElementById("confirm-action-cancel");
  const exportSnapshotNote = document.getElementById("export-snapshot-note");
  const exportSnapshotWindowHint = document.getElementById("export-snapshot-window-hint");
  const exportSnapshotEstimate = document.getElementById("export-snapshot-estimate");
  const historyToggleButton = document.getElementById("history-toggle-button");
  const detailHistoryPanel = document.getElementById("detail-history-panel");
  const historyDrawerTitle = document.getElementById("history-drawer-title");
  const historyDrawerContext = document.getElementById("history-drawer-context");
  const historyCloseButton = document.getElementById("history-close-button");
  const historyTimeframeSelect = document.getElementById("history-timeframe-select");
  const detailHistorySummary = document.getElementById("detail-history-summary");
  const detailHistoryNote = document.getElementById("detail-history-note");
  const detailHistoryEmpty = document.getElementById("detail-history-empty");
  const detailHistoryLoading = document.getElementById("detail-history-loading");
  const detailHistoryError = document.getElementById("detail-history-error");
  const detailHistoryContent = document.getElementById("detail-history-content");
  const historyMetricGrid = document.getElementById("history-metric-grid");
  const historyTemperatureLabel = document.getElementById("history-temperature-label");
  const historyIoLabel = document.getElementById("history-io-label");
  const historyIoModeButtons = Array.from(document.querySelectorAll("[data-history-io-mode]"));
  const historyTemperatureChart = document.getElementById("history-temperature-chart");
  const historyIoChart = document.getElementById("history-io-chart");
  const historyEventList = document.getElementById("history-event-list");
  const uiPerfPanel = document.getElementById("ui-perf-panel");
  const uiPerfSummary = document.getElementById("ui-perf-summary");
  const uiPerfRecent = document.getElementById("ui-perf-recent");
  const ledButtons = Array.from(document.querySelectorAll("[data-led-action]"));
  const diskInventorySyncButtons = Array.from(document.querySelectorAll("[data-disk-inventory-sync-mode]"));

  // Bay lookups run once per tile on every render, search keystroke and hover,
  // so they index the current slot list instead of scanning it each time.
  function getSlotById(slotNumber) {
    const slots = state.snapshot.slots || [];
    let lookup = getSlotById.lookup;
    if (!lookup || lookup.slots !== slots) {
      lookup = { slots, byNumber: new Map(slots.map((slot) => [slot.slot, slot])) };
      getSlotById.lookup = lookup;
    }
    return lookup.byNumber.get(slotNumber) || null;
  }

  // A bay prints its server label, so a chassis counting from 1
  // (slot_number_base, UniFi NVRs, #1068) reads the same on every tab. A bay
  // without a row counts like the bays that have one, as in sas_fabric_view.js.
  function formatSlotLabel(slotNumber) {
    const number = Number(slotNumber);
    if (!Number.isInteger(number)) {
      return String(slotNumber).padStart(2, "0");
    }
    const label = String(getSlotById(number)?.slot_label ?? "");
    if (/^\d+$/.test(label)) {
      return label;
    }
    const numbered = (state.snapshot?.slots || []).find((slot) => /^\d+$/.test(String(slot.slot_label ?? "")));
    const base = numbered ? Number(numbered.slot_label) - numbered.slot : Number(state.snapshot?.selected_profile?.slot_number_base);
    return String(number + (Number.isInteger(base) ? base : 0)).padStart(2, "0");
  }

  function formatScopeLabel() {
    const systemPart = state.snapshot.selected_system_id || state.selectedSystemId || "system";
    const enclosurePart = state.snapshot.selected_enclosure_id || state.selectedEnclosureId || "all-enclosures";
    return `${systemPart}-${enclosurePart}`.replace(/[^a-zA-Z0-9._-]+/g, "-");
  }

  function getSelectedSystemOption() {
    return (state.snapshot.systems || []).find((system) => system.id === state.selectedSystemId) || null;
  }

  function getSelectedEnclosureOption() {
    return (state.snapshot.enclosures || []).find((enclosure) => enclosure.id === state.selectedEnclosureId) || null;
  }

  function snapshotMatchesSelectedSystem() {
    return (state.snapshot?.selected_system_id || null) === (state.selectedSystemId || null);
  }

  function currentLiveEnclosureId() {
    if (state.selectedEnclosureId) {
      return state.selectedEnclosureId;
    }
    return snapshotMatchesSelectedSystem() ? (state.snapshot.selected_enclosure_id || null) : null;
  }

  function snapshotEnclosureKey(enclosureId) {
    return enclosureId || "__default__";
  }

  function getPreloadedSnapshotForEnclosureId(enclosureId) {
    if (!state.snapshotMode || !enclosureId) {
      return null;
    }
    return (
      state.preloadedSnapshotsByEnclosure?.[enclosureId] ||
      state.preloadedSnapshotsByEnclosure?.[snapshotEnclosureKey(enclosureId)] ||
      null
    );
  }

  function hasPreloadedSnapshotForEnclosureId(enclosureId) {
    return Boolean(getPreloadedSnapshotForEnclosureId(enclosureId));
  }

  function getPreloadedSmartSummariesForEnclosureId(enclosureId) {
    if (!state.snapshotMode || !enclosureId) {
      return state.preloadedSmartSummariesBySlot || {};
    }
    return (
      state.preloadedSnapshotSmartSummaries?.[enclosureId] ||
      state.preloadedSnapshotSmartSummaries?.[snapshotEnclosureKey(enclosureId)] ||
      state.preloadedSmartSummariesBySlot ||
      {}
    );
  }

  function applyPreloadedSnapshotForEnclosureId(enclosureId) {
    const preloadedSnapshot = getPreloadedSnapshotForEnclosureId(enclosureId);
    if (!preloadedSnapshot) {
      return false;
    }
    applySnapshot(cloneJsonValue(preloadedSnapshot));
    return true;
  }

  function currentLiveEnclosureLabel() {
    return getSelectedEnclosureOption()?.label || (snapshotMatchesSelectedSystem() ? (state.snapshot.selected_enclosure_label || null) : null);
  }

  function getSelectedProfile() {
    const selectedStorageView = getSelectedStorageViewRuntime();
    if (selectedStorageView?.kind === "ses_enclosure" && selectedStorageView.profile_id) {
      return {
        id: selectedStorageView.profile_id,
        label: selectedStorageView.profile_label || selectedStorageView.label || selectedStorageView.id,
        eyebrow: selectedStorageView.eyebrow || null,
        summary: selectedStorageView.summary || null,
        panel_title: selectedStorageView.panel_title || selectedStorageView.label || selectedStorageView.id,
        edge_label: selectedStorageView.edge_label || null,
        face_style: selectedStorageView.face_style || "generic",
        face_variant: selectedStorageView.face_variant || null,
        latch_edge: selectedStorageView.latch_edge || "bottom",
        bay_size: selectedStorageView.bay_size || null,
        row_groups: Array.isArray(selectedStorageView.row_groups) ? selectedStorageView.row_groups : [],
        slot_layout: Array.isArray(selectedStorageView.slot_layout) ? selectedStorageView.slot_layout : [],
      };
    }
    return state.snapshot.selected_profile || null;
  }

  function currentPlatform() {
    return (state.snapshot.selected_system_platform || "core").toLowerCase();
  }

  function currentPlatformContext() {
    return state.snapshot.platform_context || {};
  }

  function currentPlatformDetails() {
    const details = currentPlatformContext()?.details;
    if (!details || !Array.isArray(details.sections)) {
      return null;
    }
    const sections = details.sections.filter((section) => {
      if (!section || typeof section !== "object") {
        return false;
      }
      const entries = Array.isArray(section.entries) ? section.entries.filter(Boolean) : [];
      const groups = Array.isArray(section.groups) ? section.groups.filter(Boolean) : [];
      return entries.length || groups.length;
    });
    if (!sections.length) {
      return null;
    }
    return {
      ...details,
      sections,
    };
  }

  function storageViewRuntimeViews() {
    if (state.storageViewsRuntime?.system_id && state.storageViewsRuntime.system_id !== state.selectedSystemId) return [];
    const views = Array.isArray(state.storageViewsRuntime?.views) ? state.storageViewsRuntime.views : [];
    return [...views].sort((left, right) => (Number(left.order) || 0) - (Number(right.order) || 0));
  }

  function isMainUiStorageViewRuntimeOption(view) {
    return Boolean(view) && view.enabled !== false && view.render?.show_in_main_ui !== false;
  }

  function getMainUiStorageViewRuntimeOptions() {
    return storageViewRuntimeViews().filter(isMainUiStorageViewRuntimeOption);
  }

  function getStorageViewRuntimeById(viewId) {
    return storageViewRuntimeViews().find((view) => view.id === viewId) || null;
  }

  function resolveInitialSnapshotSelection(bootstrapData, isSnapshotMode, locationSearch = "") {
    const requestedStorageViewId = typeof bootstrapData.initialSelectedStorageViewId === "string"
      ? bootstrapData.initialSelectedStorageViewId.trim()
      : "";
    const availableViews = Array.isArray(bootstrapData.storageViewsRuntime?.views)
      ? bootstrapData.storageViewsRuntime.views
      : [];
    const locationParams = new URLSearchParams(locationSearch);
    const explicitStorageViewId = locationParams.get("storage_view_id") || "";
    const explicitEnclosureId = locationParams.get("enclosure_id") || "";
    const defaultSelection = String(bootstrapData.storageViewsRuntime?.default_selection || "");
    const defaultStorageViewId = defaultSelection.startsWith("view:")
      ? defaultSelection.slice("view:".length)
      : "";
    const validDefaultStorageViewId = availableViews.some(
      (view) => view.id === defaultStorageViewId && isMainUiStorageViewRuntimeOption(view)
    ) ? defaultStorageViewId : "";
    const storageViewId = isSnapshotMode
      ? (availableViews.some((view) => view.id === requestedStorageViewId && isMainUiStorageViewRuntimeOption(view))
        ? requestedStorageViewId
        : "")
      : (explicitStorageViewId || (explicitEnclosureId ? "" : validDefaultStorageViewId));
    const unresolvedSnapshotView = Boolean(
      isSnapshotMode && requestedStorageViewId && !storageViewId
    );
    const selectedSlot = Number.isInteger(bootstrapData.initialSelectedSlot) && !unresolvedSnapshotView
      ? bootstrapData.initialSelectedSlot
      : null;
    return { selectedSlot, storageViewId };
  }

  function dropStorageViewRuntimeSelection() {
    // A storage-view slot index means nothing without its view: leaving it in
    // state would highlight an unrelated physical bay on the live grid.
    if (state.selectedStorageViewRuntimeId) {
      state.selectedSlot = null;
    }
    state.selectedStorageViewRuntimeId = "";
  }

  // A view slot is no bay number either. When the view loses the slot, the bay
  // with the same number must not take its place (#2036).
  function dropMissingSelection() {
    if (state.selectedSlot === null) return;
    const inView = Boolean(getSelectedStorageViewRuntime());
    if (inView ? getSelectedStorageViewRuntimeSlot(state.selectedSlot) : getSlotById(state.selectedSlot)) return;
    state.selectedSlot = null;
    state.history.panelRequestToken += 1;
    Object.assign(state.history, { panelLoading: false, panelError: null, panelFreshness: null });
  }

  // The live bay behind the selection. In a view it is the bay that the slot is linked to, never the same number.
  function getSelectedLiveSlot() {
    return state.selectedStorageViewRuntimeId
      ? getLiveBackedStorageViewSlot(getSelectedStorageViewRuntime(), getSelectedStorageViewRuntimeSlot(state.selectedSlot))
      : getSlotById(state.selectedSlot);
  }

  function ensureStorageViewRuntimeSelection(preferVisible = false) {
    const views = storageViewRuntimeViews();
    const mainUiViews = getMainUiStorageViewRuntimeOptions();
    if (!views.length) {
      dropStorageViewRuntimeSelection();
      return null;
    }
    if (state.selectedStorageViewRuntimeId && mainUiViews.some((view) => view.id === state.selectedStorageViewRuntimeId)) {
      return getStorageViewRuntimeById(state.selectedStorageViewRuntimeId);
    }
    if (preferVisible) {
      const preferredVisible = mainUiViews[0] || null;
      dropStorageViewRuntimeSelection();
      state.selectedStorageViewRuntimeId = preferredVisible?.id || "";
      return preferredVisible || null;
    }
    dropStorageViewRuntimeSelection();
    return null;
  }

  function getSelectedStorageViewRuntime() {
    return ensureStorageViewRuntimeSelection(false);
  }

  function getSelectedStorageViewRuntimeSlot(slotIndex) {
    if (slotIndex === null || slotIndex === undefined || slotIndex === "") {
      return null;
    }
    const normalizedSlotIndex = Number(slotIndex);
    if (!Number.isInteger(normalizedSlotIndex)) {
      return null;
    }
    return storageViewRuntimeSlotByIndex(getSelectedStorageViewRuntime(), normalizedSlotIndex);
  }

  function storageViewRuntimeSlotByIndex(view, slotIndex) {
    const slots = Array.isArray(view?.slots) ? view.slots : [];
    let lookup = storageViewRuntimeSlotByIndex.lookup;
    if (!lookup || lookup.slots !== slots) {
      lookup = { slots, byIndex: new Map(slots.map((slot) => [Number(slot.slot_index), slot])) };
      storageViewRuntimeSlotByIndex.lookup = lookup;
    }
    return lookup.byIndex.get(slotIndex) || null;
  }

  function activeLayoutRows() {
    const selectedView = getSelectedStorageViewRuntime();
    return Array.isArray(selectedView?.slot_layout) && selectedView.slot_layout.length
      ? selectedView.slot_layout
      : (state.layoutRows || []);
  }

  function currentLayoutSlotCount() {
    const selectedView = getSelectedStorageViewRuntime();
    if (selectedView) {
      return Number(selectedView.slot_count) || countLayoutSlots(activeLayoutRows()) || 0;
    }
    return Number(state.snapshot.layout_slot_count) || countLayoutSlots(activeLayoutRows()) || 0;
  }

  function selectorLabelForEnclosureOption(enclosure) {
    const kind = state.snapshotMode ? "Saved copy" : "Enclosure";
    return `${kind} · ${enclosure?.label || enclosure?.id || "Unknown enclosure"}`;
  }

  function isSavedChassisView(view) {
    return view?.kind === "ses_enclosure";
  }

  function storageViewKindLabel(view) {
    // A chassis view that follows the system's layout (the generated Primary
    // Chassis, for example) is not a saved layout of its own (#953).
    if (isSavedChassisView(view)) {
      return view?.profile_pinned === false ? "Chassis" : "Saved view";
    }
    return "Storage view";
  }

  function selectorLabelForStorageViewOption(view) {
    const suffixes = [];
    if (view?.render?.show_in_main_ui === false) {
      suffixes.push("maintenance");
    }
    if (isSavedChassisView(view) && view?.backing_enclosure_label) {
      suffixes.push(`mirrors ${view.backing_enclosure_label}`);
    }
    return `${storageViewKindLabel(view)} · ${view?.label || view?.id || "Storage View"}${suffixes.length ? ` (${suffixes.join(" / ")})` : ""}`;
  }

  // The one reader of a bay's occupancy on the page (#1218): "present",
  // "empty" or "unknown". Slot views say `present`, storage-view runtime slots
  // say `occupied`, and `presence_known: false` means nobody read the bay.
  // `slot_occupancy` in app/models/domain.py is the server's twin.
  function slotOccupancy(slot) {
    if (!slot || slot.presence_known === false) return "unknown";
    const flag = typeof slot.present === "boolean" ? slot.present : slot.occupied;
    if (typeof flag !== "boolean") return "unknown";
    return flag ? "present" : "empty";
  }


  const {
    buildNvmeRuntimeTileMarkup, buildSatadomRuntimeTileMarkup, isSatadomBootTemplate,
    buildEmbeddedBootMediaRuntimeTileMarkup, nvmeCarrierBoardLayout, nvmeCarrierSlotMetrics,
    storageViewRuntimeShortLabel, storageViewRuntimeSecondaryLabel, storageViewRuntimeTertiaryLabel,
    chooseStateChipSpot, scrollTileIntoShell,
  } = window.createStorageViewTiles({ slotOccupancy, escapeHtml, stateLabel });

  function storageViewRuntimeMatchesFilter(slot) {
    if (!state.search) {
      return true;
    }
    const haystack = [
      slot?.slot_label,
      slot?.serial,
      slot?.device_name,
      slot?.pool_name,
      slot?.transport_address,
      slot?.placement_key,
      diskHealthView(slot, getStorageViewSmartSummaryEntry(getSelectedStorageViewRuntime(), slot)?.data, state.snapshotExportMeta?.generated_at).label,
      slot?.model,
      slot?.description,
    ].filter(Boolean).join(" ").toLowerCase();
    return haystack.includes(state.search);
  }

  // Grid renders pass the context they already built, so a heat-map render
  // evaluates the metric once instead of once per tile (#461).
  function buildStorageViewRuntimeTooltip(slot, selectedView, heatmapContext = null) {
    if (!slot) {
      return "";
    }
    return buildStorageViewTooltipLines(slot, selectedView, getStorageViewSmartSummaryEntry(selectedView, slot), heatmapContext).join("\n");
  }

  // What tiles, details and counts say until a saved view is read again.
  function withheldStorageViewText() {
    return state.storageViewsRuntimeError ? "Storage view unavailable. Retry the refresh." : "Refreshing storage view...";
  }

  function renderStorageViewGrid(selectedView, target = grid) {
    hideSlotTooltip();
    target.innerHTML = "";
    const slotLayout = Array.isArray(selectedView?.slot_layout) ? selectedView.slot_layout : [];
    const slotsByIndex = new Map((selectedView?.slots || []).map((slot) => [Number(slot.slot_index), slot]));
    const peerContext = getSelectedPeerContext();
    const profile = buildViewProfile();
    const heatmapContext = buildHeatmapContext();
    const runtimeStale = state.storageViewsOutdated;
    renderHeatmapControls(heatmapContext);

    if (selectedView.kind === "nvme_carrier") {
      const boardLayout = nvmeCarrierBoardLayout(selectedView);
      const board = document.createElement("div");
      board.className = ["nvme-carrier-canvas", boardLayout.className].filter(Boolean).join(" ");
      const boardImage = document.createElement("img");
      boardImage.className = "nvme-carrier-board-image";
      boardImage.src = boardLayout.imageSrc;
      boardImage.alt = "";
      boardImage.setAttribute("aria-hidden", "true");
      board.appendChild(boardImage);
      const orderedSlots = slotLayout.flat().filter((slotValue) => Number.isInteger(slotValue));

      orderedSlots.forEach((slotValue, orderIndex) => {
        let slot = slotsByIndex.get(Number(slotValue)) || {
          slot_index: Number(slotValue),
          slot_label: `Slot ${Number(slotValue) + 1}`,
          occupied: false,
          presence_known: false,
          state: "unknown",
          slot_size: null,
        };
        if (runtimeStale) {
          slot = {
            slot_index: slot.slot_index, slot_label: slot.slot_label, slot_size: slot.slot_size || null,
            occupied: false, presence_known: false, state: "unknown",
          };
        }
        const visualState = slot.state === "matched" ? "healthy" : slot.state;
        const tile = document.createElement("button");
        tile.type = "button";
        tile.className = `slot-tile state-${visualState} storage-view-slot storage-view-slot-nvme storage-view-slot-nvme-absolute`;
        tile.dataset.slot = String(slot.slot_index);
        tile.dataset.slotOrder = String(orderIndex);
        if (slot.slot_size) {
          tile.dataset.slotSize = String(slot.slot_size);
        } else {
          delete tile.dataset.slotSize;
        }
        const metrics = nvmeCarrierSlotMetrics(slot, orderIndex, boardLayout);
        tile.style.left = metrics.left;
        tile.style.top = metrics.top;
        tile.style.width = metrics.width;
        tile.style.minHeight = metrics.minHeight;
        if (runtimeStale ? Boolean(state.search) : !storageViewRuntimeMatchesFilter(slot)) {
          tile.classList.add("filtered-out");
        }
        if (state.selectedSlot === slot.slot_index) {
          tile.classList.add("selected");
        }
        tile.innerHTML = buildNvmeRuntimeTileMarkup(slot, selectedView);
        if (!runtimeStale) applyHeatmapToTile(tile, heatmapContext, slot.slot_index);
        bayName(tile, runtimeStale ? withheldStorageViewText() : buildStorageViewRuntimeTooltip(slot, selectedView, heatmapContext), "");
        board.appendChild(tile);
      });

      const edgeNote = document.createElement("div");
      edgeNote.className = "nvme-carrier-edge-note";
      edgeNote.textContent = boardLayout.edgeNote;
      board.appendChild(edgeNote);

      target.appendChild(board);
      return;
    }

    const geometry = buildChassisGeometry(profile, slotLayout);
    const appendTile = (container, slotValue, tileIndex = null, breakpoints = []) => {
      if (!Number.isInteger(slotValue)) {
        const gapTile = document.createElement("div");
        gapTile.className = "slot-gap";
        if (tileIndex !== null && breakpoints.includes(tileIndex + 1)) {
          gapTile.classList.add("group-divider-after");
        }
        gapTile.setAttribute("aria-hidden", "true");
        container.appendChild(gapTile);
        return;
      }

      const slot = slotsByIndex.get(Number(slotValue)) || {
        slot_index: Number(slotValue),
        slot_label: `Slot ${Number(slotValue) + 1}`,
        occupied: false,
        presence_known: false,
        state: "unknown",
        slot_size: null,
      };
      const visualState = slot.state === "matched" ? "healthy" : slot.state;
      const liveSlot = getLiveBackedStorageViewSlot(selectedView, slot);
      const withheld = runtimeStale && !liveSlot;
      const tile = document.createElement("button");
      tile.type = "button";
      tile.className = liveSlot
        ? `slot-tile state-${liveSlot.state || "unknown"}`
        : `slot-tile state-${withheld ? "unknown" : visualState} storage-view-slot`;
      if (selectedView.kind === "boot_devices") {
        tile.classList.add("storage-view-slot-boot");
      }
      if (liveSlot ? !passesFilter(liveSlot) : (withheld ? Boolean(state.search) : !storageViewRuntimeMatchesFilter(slot))) {
        tile.classList.add("filtered-out");
      }
      if (state.selectedSlot === slot.slot_index) {
        tile.classList.add("selected");
      } else if (liveSlot && peerContext.active && peerContext.peerSlots.has(slot.slot_index)) {
        tile.classList.add("peer-highlight");
      } else if (liveSlot && peerContext.active) {
        tile.classList.add("peer-dimmed");
      }
      if (tileIndex !== null && breakpoints.includes(tileIndex + 1)) {
        tile.classList.add("group-divider-after");
      }
      tile.dataset.slot = String(slot.slot_index);
      if (slot.slot_size) {
        tile.dataset.slotSize = String(slot.slot_size);
      } else {
        delete tile.dataset.slotSize;
      }
      if (liveSlot) {
        tile.setAttribute("aria-describedby", "slot-tooltip");
      }
      tile.innerHTML = withheld
        ? `
          <span class="slot-status-led" aria-hidden="true"></span>
          <span class="slot-number">${escapeHtml(slot.slot_label)}</span>
          <span class="slot-device">${state.storageViewsRuntimeError ? "Unavailable" : "Updating..."}</span>
          <span class="slot-pool"></span>
          <span class="slot-tertiary"></span>
          <span class="slot-latch" aria-hidden="true"></span>`
        : selectedView.kind === "boot_devices"
          ? (isSatadomBootTemplate(selectedView)
            ? buildSatadomRuntimeTileMarkup(slot, selectedView)
            : buildEmbeddedBootMediaRuntimeTileMarkup(slot))
          : liveSlot
            ? buildLiveSlotTileMarkup(liveSlot, sharedMountPoolName(state.snapshot?.slots, currentPlatform()))
          : `
            <span class="slot-status-led" aria-hidden="true"></span>
            <span class="slot-number">${escapeHtml(slot.slot_label)}</span>
            <span class="slot-device"><bdi>${escapeHtml(storageViewRuntimeShortLabel(slot))}</bdi></span>
            <span class="slot-pool">${escapeHtml(storageViewRuntimeSecondaryLabel(slot) || storageViewRuntimeTertiaryLabel(slot) || stateLabel(slot))}</span>
            <span class="slot-tertiary">${escapeHtml(storageViewRuntimeTertiaryLabel(slot))}</span>
            <span class="slot-latch" aria-hidden="true"></span>
          `;
      if (!withheld) applyHeatmapToTile(tile, heatmapContext, slot.slot_index);
      if (liveSlot) bayName(tile, slotAccessibleName(liveSlot), slotNameLead(liveSlot));
      else bayName(tile, withheld ? withheldStorageViewText() : buildStorageViewRuntimeTooltip(slot, selectedView, heatmapContext), "");
      container.appendChild(tile);
    };

    // Strips and other printed bay numbers follow this view's own bays.
    renderChassisRows(slotLayout, geometry, appendTile, target, (slotValue) => storageViewStripSlotLabel(slotsByIndex, slotValue));
  }

  function renderLiveNvmeCarrierGrid(selectedProfile, target = grid) {
    hideSlotTooltip();
    target.innerHTML = "";
    const slotLayout = activeLayoutRows();
    const slotsByNumber = new Map(state.snapshot.slots.map((slot) => [slot.slot, slot]));
    const peerContext = getSelectedPeerContext();
    const boardLayout = nvmeCarrierBoardLayout(selectedProfile);
    const heatmapContext = buildHeatmapContext();
    renderHeatmapControls(heatmapContext);
    const board = document.createElement("div");
    board.className = ["nvme-carrier-canvas", boardLayout.className].filter(Boolean).join(" ");
    const boardImage = document.createElement("img");
    boardImage.className = "nvme-carrier-board-image";
    boardImage.src = boardLayout.imageSrc;
    boardImage.alt = "";
    boardImage.setAttribute("aria-hidden", "true");
    board.appendChild(boardImage);

    slotLayout.flat().filter((slotValue) => Number.isInteger(slotValue)).forEach((slotValue, orderIndex) => {
      const slotNumber = Number(slotValue);
      const liveSlot = slotsByNumber.get(slotNumber) || {
        slot: slotNumber,
        slot_label: formatSlotLabel(slotNumber),
        state: "unknown",
      };
      const slotSize = boardLayout.defaultSlotSize || "";
      const displaySlot = {
        slot_index: liveSlot.slot,
        slot_label: liveSlot.slot_label || formatSlotLabel(slotNumber),
        occupied: slotOccupancy(liveSlot) === "present",
        presence_known: slotOccupancy(liveSlot) !== "unknown",
        state: liveSlot.state || "unknown",
        slot_size: slotSize,
        device_name: liveSlot.device_name || null,
        pool_name: liveSlot.pool_name || null,
        transport_address: liveSlot.operator_context?.transport_address || liveSlot.operator_context?.pcie_address || null,
        placement_key: liveSlot.operator_context?.placement_key || null,
        serial: liveSlot.serial || null,
        model: liveSlot.model || null,
      };
      const tile = document.createElement("button");
      tile.type = "button";
      tile.className = `slot-tile state-${liveSlot.state || "unknown"} storage-view-slot storage-view-slot-nvme storage-view-slot-nvme-absolute`;
      if (!passesFilter(liveSlot)) {
        tile.classList.add("filtered-out");
      }
      if (state.selectedSlot === liveSlot.slot) {
        tile.classList.add("selected");
      } else if (peerContext.active && peerContext.peerSlots.has(liveSlot.slot)) {
        tile.classList.add("peer-highlight");
      } else if (peerContext.active) {
        tile.classList.add("peer-dimmed");
      }
      tile.dataset.slot = String(liveSlot.slot);
      tile.dataset.slotSize = slotSize;
      const metrics = nvmeCarrierSlotMetrics(displaySlot, orderIndex, boardLayout);
      tile.style.left = metrics.left;
      tile.style.top = metrics.top;
      tile.style.width = metrics.width;
      tile.style.minHeight = metrics.minHeight;
      tile.setAttribute("aria-describedby", "slot-tooltip");
      tile.innerHTML = buildNvmeRuntimeTileMarkup(displaySlot, { kind: "nvme_carrier" });
      applyHeatmapToTile(tile, heatmapContext, liveSlot.slot);
      bayName(tile, `${slotLocationLabel(liveSlot)}, ${slotAccessibleName(liveSlot)}`, "");
      board.appendChild(tile);
    });

    const edgeNote = document.createElement("div");
    edgeNote.className = "nvme-carrier-edge-note";
    edgeNote.textContent = boardLayout.edgeNote;
    board.appendChild(edgeNote);

    target.appendChild(board);
  }

  function usesGenericPersistentIdLabel() {
    return ["scale", "linux", "esxi"].includes(currentPlatform());
  }

  function buildViewProfile() {
    const selectedStorageView = getSelectedStorageViewRuntime();
    const profile = getSelectedProfile();
    const system = getSelectedSystemOption();
    const enclosure = getSelectedEnclosureOption();
    const enclosureLabel = enclosure?.label || currentLiveEnclosureLabel() || "Enclosure";
    const systemLabel = system?.label || state.snapshot.selected_system_label || "TrueNAS JBOD Enclosure UI";
    if (!selectedStorageView && enclosure?.kind === "virtual") {
      return {
        profileId: null,
        profileLabel: null,
        eyebrow: `${systemLabel} / All disks`,
        summary: state.snapshot.selected_system_platform === "proxmox"
          ? "Local disks on this cluster member. Positions here are not physical bays."
          : "Disks on this system, numbered in the order TrueNAS lists them. Positions here are not physical bays.",
        enclosureTitle: enclosureLabel,
        edgeLabel: "Not a physical layout",
        faceStyle: "generic",
        faceVariant: null,
        latchEdge: "bottom",
        baySize: null,
        rowGroups: [],
        slotLayout: activeLayoutRows(),
        slotCount: Number(state.snapshot.layout_slot_count) || countLayoutSlots(activeLayoutRows()),
      };
    }
    if (selectedStorageView) {
      const baseSummary =
        selectedStorageView.kind === "nvme_carrier"
          ? "Slots on the internal NVMe carrier card."
          : selectedStorageView.kind === "boot_devices"
            ? "Boot drives."
            : selectedStorageView.backing_enclosure_label
              ? `Saved layout for ${selectedStorageView.backing_enclosure_label}.`
              : "Saved view.";
      return {
        profileId: profile?.id || selectedStorageView.profile_id || null,
        profileLabel: profile?.label || selectedStorageView.profile_label || null,
        eyebrow:
          selectedStorageView.kind === "ses_enclosure"
            ? (profile?.eyebrow || `${systemLabel} / ${storageViewKindLabel(selectedStorageView)}`)
            : `${systemLabel} / ${storageViewKindLabel(selectedStorageView)}`,
        summary:
          selectedStorageView.kind === "ses_enclosure"
            ? (selectedStorageView.notes?.[0] || profile?.summary || baseSummary)
            : (selectedStorageView.notes?.[0] || baseSummary),
        enclosureTitle:
          selectedStorageView.kind === "ses_enclosure"
            ? (profile?.panel_title || selectedStorageView.label || selectedStorageView.id)
            : (selectedStorageView.label || selectedStorageView.id),
        edgeLabel:
          selectedStorageView.kind === "nvme_carrier"
            ? (selectedStorageView.template_id === "aoc-slg4-2h8m2-2" ? "PCIe edge / M2-1 lower slot" : "PCIe edge / slot 1")
            : selectedStorageView.kind === "ses_enclosure"
              ? (profile?.edge_label || "Front of chassis")
              : "Storage view",
        faceStyle:
          selectedStorageView.kind === "nvme_carrier"
            ? "nvme-carrier"
            : selectedStorageView.kind === "boot_devices"
              ? "boot-devices"
              : selectedStorageView.kind === "ses_enclosure"
                ? (profile?.face_style || "generic")
                : "generic",
        faceVariant: selectedStorageView.kind === "ses_enclosure" ? (profile?.face_variant || null) : null,
        latchEdge:
          selectedStorageView.kind === "ses_enclosure"
            ? (profile?.latch_edge || "bottom")
            : "bottom",
        baySize: selectedStorageView.kind === "ses_enclosure" ? (profile?.bay_size || null) : "2.5",
        rowGroups: Array.isArray(profile?.row_groups) ? profile.row_groups : [],
        slotLayout: Array.isArray(selectedStorageView.slot_layout) ? selectedStorageView.slot_layout : [],
        slotCount: Number(selectedStorageView.slot_count) || countLayoutSlots(selectedStorageView.slot_layout || []),
      };
    }
    return {
      profileId: profile?.id || null,
      profileLabel: profile?.label || null,
      eyebrow: profile?.eyebrow || systemLabel,
      summary: profile?.summary || "Front view of the selected enclosure. Click a bay for details.",
      enclosureTitle: (state.snapshot.enclosures || []).length > 1 ? enclosureLabel : (profile?.panel_title || enclosureLabel),
      edgeLabel: profile?.edge_label || "System front",
      faceStyle: profile?.face_style || "generic",
      faceVariant: profile?.face_variant || null,
      latchEdge: profile?.latch_edge || "bottom",
      baySize: profile?.bay_size || null,
      rowGroups: Array.isArray(profile?.row_groups) ? profile.row_groups : [],
      slotLayout: Array.isArray(profile?.slot_layout) ? profile.slot_layout : [],
      slotCount: Number(state.snapshot.layout_slot_count) || countLayoutSlots(activeLayoutRows()),
    };
  }

  function currentEnclosureAliasScopeKey() {
    const enclosure = getSelectedEnclosureOption();
    const systemId = state.selectedSystemId || state.snapshot?.selected_system_id || "";
    const baseEnclosureId = String(enclosure?.id || "").split("::", 1)[0];
    return systemId && baseEnclosureId ? JSON.stringify([String(systemId), baseEnclosureId]) : null;
  }

  function enclosureAliasEditorAvailable() {
    const enclosure = getSelectedEnclosureOption();
    return Boolean(
      !state.snapshotMode
      && !state.selectedStorageViewRuntimeId
      && enclosure
      && enclosure.kind !== "virtual"
      && !String(enclosure.id || "").startsWith("virtual-system:")
    );
  }

  function renderEnclosureAliasEditor() {
    if (!enclosureAliasEditButton || !enclosureAliasForm) {
      return;
    }
    const available = enclosureAliasEditorAvailable();
    const scopeKey = currentEnclosureAliasScopeKey();
    if (!available || (state.enclosureAliasEditorOpen && state.enclosureAliasEditorScopeKey !== scopeKey)) {
      state.enclosureAliasEditorGeneration = (state.enclosureAliasEditorGeneration || 0) + 1;
      state.enclosureAliasEditorOpen = false;
      state.enclosureAliasEditorScopeKey = null;
    }
    enclosureAliasEditButton.classList.toggle("hidden", !available || state.enclosureAliasEditorOpen);
    enclosureAliasForm.classList.toggle("hidden", !available || !state.enclosureAliasEditorOpen);
    const enclosure = getSelectedEnclosureOption();
    if (enclosureAliasRawHint) {
      enclosureAliasRawHint.textContent = enclosure?.raw_label ? `Reported name: ${enclosure.raw_label}` : "";
    }
  }

  function openEnclosureAliasEditor() {
    if (!enclosureAliasEditorAvailable() || !enclosureAliasForm || !enclosureAliasInput) {
      return;
    }
    const enclosure = getSelectedEnclosureOption();
    state.enclosureAliasEditorOpen = true;
    state.enclosureAliasEditorGeneration = (state.enclosureAliasEditorGeneration || 0) + 1;
    state.enclosureAliasEditorScopeKey = currentEnclosureAliasScopeKey();
    enclosureAliasInput.value = enclosure?.alias || "";
    if (enclosureAliasRawHint) {
      enclosureAliasRawHint.textContent = enclosure?.raw_label ? `Reported name: ${enclosure.raw_label}` : "";
    }
    enclosureAliasEditButton?.classList.add("hidden");
    enclosureAliasForm.classList.remove("hidden");
    enclosureAliasInput.focus();
    enclosureAliasInput.select();
  }

  function closeEnclosureAliasEditor(restoreFocus = false) {
    state.enclosureAliasEditorGeneration = (state.enclosureAliasEditorGeneration || 0) + 1;
    state.enclosureAliasEditorOpen = false;
    state.enclosureAliasEditorScopeKey = null;
    enclosureAliasForm?.classList.add("hidden");
    if (enclosureAliasEditorAvailable()) {
      enclosureAliasEditButton?.classList.remove("hidden");
    }
    if (restoreFocus) {
      enclosureAliasEditButton?.focus();
    }
  }

  function handleEnclosureAliasEditorKeydown(event) {
    if (event.key !== "Escape") {
      return;
    }
    event.preventDefault();
    closeEnclosureAliasEditor(true);
  }

  async function submitEnclosureAlias(event) {
    event?.preventDefault();
    if (writeBlockedByPolicy()) {
      return;
    }
    const enclosure = getSelectedEnclosureOption();
    const scopeKey = currentEnclosureAliasScopeKey();
    if (!enclosure || !enclosureAliasInput || !enclosureAliasEditorAvailable()
      || !state.enclosureAliasEditorOpen || state.enclosureAliasEditorScopeKey !== scopeKey) {
      return;
    }
    const baseEnclosureId = String(enclosure.id || "").split("::", 1)[0];
    if (!baseEnclosureId) {
      setStatus("The selected enclosure has no persistent identity.", "error");
      return;
    }
    const params = new URLSearchParams();
    const systemId = state.selectedSystemId || state.snapshot?.selected_system_id;
    const liveEnclosureId = currentLiveEnclosureId();
    if (systemId) params.set("system_id", systemId);
    if (liveEnclosureId) params.set("enclosure_id", liveEnclosureId);
    const draft = enclosureAliasInput.value;
    const label = draft.trim() || null;
    const selectionEpoch = state.selectionEpoch || 0;
    const mappingDraft = state.mappingDraftRevision || 0;
    let refreshToken = state.latestRefreshToken || 0;
    let editorGeneration = (state.enclosureAliasEditorGeneration || 0) + 1;
    state.enclosureAliasEditorGeneration = editorGeneration;
    let editorOpen = true;
    const ownsCompletion = () => scopeKey === currentEnclosureAliasScopeKey()
      && liveEnclosureId === currentLiveEnclosureId() && enclosureAliasEditorAvailable()
      && selectionEpoch === (state.selectionEpoch || 0)
      && refreshToken >= (state.lastPrimaryRefresh || 0)
      && mappingDraft === (state.mappingDraftRevision || 0)
      && editorGeneration === (state.enclosureAliasEditorGeneration || 0)
      && state.enclosureAliasEditorOpen === editorOpen
      && state.enclosureAliasEditorScopeKey === (editorOpen ? scopeKey : null)
      && enclosureAliasInput.value === draft;
    // The write still changes A after navigation. Retire A's cached labels,
    // but do not close, report into, or force-refresh a successor scope/draft.
    const retireCachedNames = () => {
      for (const [key, snapshot] of Object.entries(state.snapshotReuseCache || {})) {
        if (snapshot.selected_system_id === systemId) delete state.snapshotReuseCache[key];
      }
      if (state.sasFabric) state.sasFabric.scopeKey = null;
    };
    try {
      await fetchJson(`/api/sas-fabric/aliases?${params.toString()}`, {
        waitStatus: () => ownsCompletion() && statusText,
        method: "POST",
        readUiAuth: true,
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          object_id: baseEnclosureId,
          object_kind: "enclosure",
          label,
          scope: "system",
        }),
      });
      retireCachedNames();
      if (!ownsCompletion()) return;
      closeEnclosureAliasEditor(true);
      editorGeneration = state.enclosureAliasEditorGeneration || 0;
      editorOpen = false;
      setStatus(label ? "Enclosure name saved." : "Enclosure name cleared.");
      if (state.mappingFormDirty) return;
      // Admit the readback's own refresh token; all other ownership stays pinned.
      refreshToken = (state.latestRefreshToken || 0) + 1;
      await refreshSnapshot(true, "enclosure-alias", ownsCompletion);
    } catch (error) {
      if (error.unknown) retireCachedNames(); // The new name may have been saved.
      if (!ownsCompletion()) return;
      if (error.unknown) return checkChange(error);
      handleWriteRejection(error);
      setStatus(error?.message || "Enclosure name could not be saved.", "error");
      enclosureAliasInput.focus();
    }
  }

  function confirmActionDialog(title, message, confirmLabel = "Continue", fallbackFocus = null) {
    // Inside another page, which could cover a dialog of this page, the browser itself asks.
    if (window.top !== window.self) return Promise.resolve(window.confirm(message));
    if (!confirmActionDialogEl || !confirmActionConfirm || !confirmActionCancel || confirmActionDialogEl.open) return Promise.resolve(false);
    if (confirmActionTitle && title) confirmActionTitle.textContent = title;
    if (confirmActionMessage) confirmActionMessage.textContent = message;
    confirmActionConfirm.textContent = confirmLabel;
    const returnFocus = document.activeElement || fallbackFocus || null;
    return new Promise((resolve) => {
      let settled = false;
      const finish = (accepted) => {
        if (settled) return;
        settled = true;
        confirmActionConfirm.removeEventListener("click", onConfirm);
        confirmActionCancel.removeEventListener("click", onCancel);
        confirmActionDialogEl.removeEventListener("cancel", onDialogCancel);
        if (typeof confirmActionDialogEl.close === "function" && confirmActionDialogEl.open) confirmActionDialogEl.close();
        else confirmActionDialogEl.removeAttribute("open");
        if (returnFocus && returnFocus.isConnected !== false) returnFocus.focus?.();
        else fallbackFocus?.focus?.();
        resolve(accepted);
      };
      const onConfirm = () => finish(true);
      const onCancel = () => finish(false);
      const onDialogCancel = (event) => { event.preventDefault?.(); finish(false); };
      confirmActionConfirm.addEventListener("click", onConfirm);
      confirmActionCancel.addEventListener("click", onCancel);
      confirmActionDialogEl.addEventListener("cancel", onDialogCancel);
      if (typeof confirmActionDialogEl.showModal === "function") confirmActionDialogEl.showModal();
      else confirmActionDialogEl.setAttribute("open", "");
      confirmActionCancel.focus?.();
    });
  }

  async function clearEnclosureAlias() {
    if (!enclosureAliasInput) return;
    const scopeKey = currentEnclosureAliasScopeKey();
    if (!(await confirmActionDialog("Remove enclosure name?", "Remove this enclosure name? The name reported by the hardware will be shown instead.", "Remove name", enclosureAliasClear))) return;
    // Unlike window.confirm, the dialog lets the page go on, for example with the Back button.
    if (scopeKey !== currentEnclosureAliasScopeKey()) return;
    enclosureAliasInput.value = "";
    await submitEnclosureAlias();
  }

  function normalizeDriveScaleCandidate(value) {
    if (!value) {
      return null;
    }
    const text = String(value).trim().toLowerCase();
    if (!text) {
      return null;
    }
    if (text.includes("3.5")) {
      return "3.5";
    }
    if (text.includes("2.5") || text.includes("u.2") || text.includes("u2") || text.includes("m.2") || text.includes("m2")) {
      return "2.5";
    }
    return null;
  }

  function countLayoutSlots(rows) {
    return (rows || []).reduce(
      (total, row) => total + (Array.isArray(row) ? row.filter((slotNumber) => Number.isInteger(slotNumber)).length : 0),
      0
    );
  }

  function normalizeLayoutRows(rows) {
    return Array.isArray(rows) ? rows.filter((row) => Array.isArray(row)) : [];
  }

  function normalizeGeometryRowGroups(profile) {
    const rawGroups = Array.isArray(profile?.rowGroups)
      ? profile.rowGroups
      : (Array.isArray(profile?.row_groups) ? profile.row_groups : []);
    return rawGroups
      .map((value) => Number(value))
      .filter((value) => Number.isInteger(value) && value > 0);
  }

  function inferDominantDriveScale(profile, slotCount = currentLayoutSlotCount()) {
    profile = profile || {};
    const baySize = profile.baySize || profile.bay_size || null;
    const faceStyle = profile.faceStyle || profile.face_style || "generic";
    if (baySize === "3.5" || baySize === "2.5") {
      return baySize;
    }

    if (faceStyle === "unifi-drive") {
      return "3.5";
    }

    if (faceStyle === "top-loader") {
      return "3.5";
    }

    if (slotCount <= 2) {
      return "2.5";
    }

    const counts = { "3.5": 0, "2.5": 0 };
    (state.snapshot.slots || []).forEach((slot) => {
      const smartEntry = getSmartSummaryEntry(slot);
      const candidate = normalizeDriveScaleCandidate(smartEntry?.data?.form_factor);
      if (candidate) {
        counts[candidate] += 1;
      }
    });

    if (counts["3.5"] || counts["2.5"]) {
      return counts["3.5"] >= counts["2.5"] ? "3.5" : "2.5";
    }

    if (faceStyle === "front-drive" || faceStyle === "rear-drive") {
      return "3.5";
    }

    return "default";
  }

  function inferChassisLayoutMode(profile, driveScale, layoutRows = activeLayoutRows(), slotCount = currentLayoutSlotCount()) {
    profile = profile || {};
    const faceStyle = profile.faceStyle || profile.face_style || "generic";
    const rowCount = normalizeLayoutRows(layoutRows).length || 0;

    if (faceStyle === "nvme-carrier") {
      return "nvme-carrier";
    }

    if (faceStyle === "boot-devices") {
      return "boot-devices";
    }

    if (faceStyle === "unifi-drive") {
      return rowCount > 1 ? "unifi-2row" : "unifi-1row";
    }

    if (slotCount <= 2) {
      return "compact";
    }

    if (faceStyle === "top-loader") {
      return driveScale === "2.5" ? "top-loader-2.5" : "top-loader-3.5";
    }

    if (faceStyle === "front-drive" || faceStyle === "rear-drive") {
      if (slotCount >= 20) {
        return driveScale === "2.5" ? "dense-2.5" : "dense-3.5";
      }
      if (slotCount >= 8) {
        return driveScale === "2.5" ? "standard-2.5" : "standard-3.5";
      }
    }

    return driveScale === "2.5" ? "compact" : "standard-3.5";
  }

  function buildChassisGeometry(profile, layoutRows = activeLayoutRows()) {
    const normalizedLayoutRows = normalizeLayoutRows(layoutRows);
    const slotCount = Number(profile?.slotCount) || countLayoutSlots(normalizedLayoutRows);
    const normalizedProfile = {
      ...(profile || {}),
      faceStyle: profile?.faceStyle || profile?.face_style || "generic",
      latchEdge: profile?.latchEdge || profile?.latch_edge || "bottom",
      baySize: profile?.baySize || profile?.bay_size || null,
    };
    const rowGroups = normalizeGeometryRowGroups(normalizedProfile);
    const driveScale = inferDominantDriveScale(normalizedProfile, slotCount);
    const layoutMode = inferChassisLayoutMode(normalizedProfile, driveScale, normalizedLayoutRows, slotCount);
    return {
      profileId: profile?.profileId || profile?.id || null,
      profileLabel: profile?.profileLabel || profile?.label || null,
      faceStyle: normalizedProfile.faceStyle,
      faceVariant: profile?.faceVariant || profile?.face_variant || null,
      latchEdge: normalizedProfile.latchEdge,
      baySize: normalizedProfile.baySize,
      rowGroups,
      layoutRows: normalizedLayoutRows,
      slotCount,
      driveScale,
      layoutMode,
    };
  }

  function applyChassisDriveScale(profile) {
    if (!chassisShell) {
      return;
    }
    const geometry = buildChassisGeometry(profile);
    chassisShell.dataset.driveScale = geometry.driveScale;
    chassisShell.dataset.layoutMode = geometry.layoutMode;
    chassisShell.dataset.layoutRows = String(geometry.layoutRows.length || 0);
  }

  function splitRowIntoGroups(row, geometry = null) {
    const selectedProfile = getSelectedProfile();
    const groups = Array.isArray(geometry?.rowGroups)
      ? geometry.rowGroups
      : (Array.isArray(selectedProfile?.row_groups) ? selectedProfile.row_groups : []);
    if (!groups.length) {
      return [row];
    }
    const totalColumns = groups.reduce((sum, value) => sum + value, 0);
    if (totalColumns !== row.length) {
      return [row];
    }
    const groupedRows = [];
    let offset = 0;
    groups.forEach((groupSize) => {
      groupedRows.push(row.slice(offset, offset + groupSize));
      offset += groupSize;
    });
    return groupedRows.filter((group) => group.length > 0);
  }

  function rowGroupBreakpoints(rowGroups) {
    if (!Array.isArray(rowGroups) || rowGroups.length <= 1) {
      return [];
    }
    const breakpoints = [];
    let offset = 0;
    rowGroups.forEach((group, index) => {
      offset += group.length;
      if (index < rowGroups.length - 1) {
        breakpoints.push(offset);
      }
    });
    return breakpoints;
  }

  // The one description of a bay grid: rows in chassis order (latch edge last),
  // split into the profile's column groups with breakpoints and the flat
  // top-loader grouping resolved. Every bay grid renders from this, so a bay
  // number is always in the same place.
  function buildLayoutGridRows(layoutRows, geometry) {
    return normalizeLayoutRows(layoutRows).map((row) => {
      const groups = splitRowIntoGroups(row, geometry);
      return {
        slots: row,
        groups,
        flatGrouped: String(geometry?.layoutMode || "").startsWith("top-loader") && groups.length > 1,
        breakpoints: rowGroupBreakpoints(groups),
      };
    });
  }

  function flatGroupedColumnTemplate(slotCount, breakpoints) {
    const columns = [];
    for (let index = 0; index < slotCount; index += 1) {
      columns.push("minmax(var(--slot-track-min-width, 0px), 1fr)");
      if (breakpoints.includes(index + 1)) {
        columns.push("10px");
      }
    }
    return columns.join(" ");
  }

  function rowGroupingMetrics(layoutMode) {
    if (String(layoutMode || "").startsWith("top-loader")) {
      return { rowGap: 7, groupGap: 2 };
    }
    return { rowGap: 14, groupGap: 6 };
  }

  function groupColumnTemplate(rowGroups, layoutMode) {
    if (!Array.isArray(rowGroups)) {
      return "";
    }
    if (rowGroups.length <= 1) {
      return rowGroups.map((group) => `minmax(0, ${group.length}fr)`).join(" ");
    }

    const totalSlots = rowGroups.reduce((sum, group) => sum + group.length, 0);
    if (!totalSlots) {
      return "";
    }

    const { rowGap, groupGap } = rowGroupingMetrics(layoutMode);
    const totalGapPixels =
      rowGap * Math.max(rowGroups.length - 1, 0) +
      groupGap * Math.max(totalSlots - rowGroups.length, 0);

    return rowGroups
      .map((group) => {
        const slotShare = group.length / totalSlots;
        const slotShareText = slotShare.toFixed(6).replace(/0+$/, "").replace(/\.$/, "");
        const internalGapPixels = groupGap * Math.max(group.length - 1, 0);
        // #1115: narrow faces set --group-min so a group keeps its bays' width.
        return `minmax(var(--group-min, 0px), calc((100% - ${totalGapPixels}px) * ${slotShareText} + ${internalGapPixels}px))`;
      })
      .join(" ");
  }

  // UniFi NVR face decoration (#1068): print, vents, lights and ports, never a
  // bay. Drawn as aria-hidden <div>s without data-slot, so everything reading
  // `.slot-tile[data-slot]` ignores it. Unknown variants draw the plain face.
  function unifiFaceVariantSpec(geometry) {
    if ((geometry?.faceStyle || geometry?.face_style) !== "unifi-drive") {
      return null;
    }
    const variant = String(geometry?.faceVariant || geometry?.face_variant || "");
    const specs = {
      unvr: {
        top: { ledBar: true, vents: 5 },
        bottom: { print: "NVR", reset: true },
        rows: {},
      },
      "unvr-pro": {
        top: { vents: 5 },
        bottom: { vents: 5, reset: true },
        // The touchscreen and the two network ports share the top row with
        // bays 1-3, so those bays sit offset from bays 4-7 below.
        rows: {
          0: {
            before: { kind: "touchscreen", share: 0.3, print: "NVR Pro" },
            after: { kind: "ports", share: 0.7 },
          },
        },
      },
    };
    // UNVR-G2 family: rounded ends, a System LED dot with the model print,
    // perforated vents (4 segments) top and bottom, trays with a handle block.
    const g2 = (print) => ({
      family: "g2",
      top: { ledDot: true, print, vents: 4, perforated: true },
      bottom: { vents: 4, perforated: true, reset: true },
      rows: {},
    });
    specs["unvr-g2"] = g2("NVR G2");
    specs["unvr-g2-pro"] = { ...g2("NVR G2 Pro"), rowStrip: { after: 0 } };
    // Enterprise NVR family: 3U with rack handles; the top edge carries the LED
    // bar, the print, the column number strips and RESET (plus a bezel
    // accessory port on the ENVR only). Bays are full-width trays.
    const envr = (print, accessoryPort) => ({
      family: "envr",
      handles: true,
      top: { ledBar: true, print, columnStrips: true, reset: true, accessoryPort },
      bottom: null,
      rows: {},
    });
    specs.envr = envr("Enterprise NVR", true);
    specs["envr-core"] = envr("Enterprise NVR Core", false);
    return Object.prototype.hasOwnProperty.call(specs, variant) ? { variant, ...specs[variant] } : null;
  }

  // Column strips print bay numbers top to bottom ("1 / 5 / 9 / 13") from the
  // labels the bays show, so a strip never disagrees with them. A saved
  // chassis view passes its own labels: the live enclosure may use another
  // layout and label base (#1070).
  function unifiFaceColumnLabels(layoutRows, rowIndexes = null, slotLabelFor = null) {
    const rows = normalizeLayoutRows(layoutRows);
    const picked = rowIndexes ? rowIndexes.map((index) => rows[index] || []) : rows;
    const columns = Math.max(0, ...picked.map((row) => row.length));
    return Array.from({ length: columns }, (_, column) =>
      picked
        .map((row) => row[column])
        .filter((slotValue) => Number.isInteger(slotValue))
        .map((slotValue) => String(Number((slotLabelFor || formatSlotLabel)(slotValue))))
        .join(" / "));
  }

  // A saved chassis view's strip label for one bay: the label the view's own
  // runtime slot carries (built from the view's pinned layout), never the live
  // enclosure's bay at the same index. Non-numeric labels keep their number.
  function storageViewStripSlotLabel(slotsByIndex, slotValue) {
    const label = String(slotsByIndex.get(Number(slotValue))?.slot_label ?? "");
    const digits = label.match(/(\d+)\s*$/);
    return digits ? digits[1] : String(Number(slotValue) + 1);
  }

  function buildUnifiFaceBand(edge, band, layoutRows = [], slotLabelFor = null) {
    const element = document.createElement("div");
    element.className = `unifi-face-band unifi-face-band-${edge}`;
    element.setAttribute("aria-hidden", "true");
    const parts = [];
    if (band?.ledBar) {
      parts.push('<span class="unifi-face-led-bar"></span>');
    }
    if (band?.ledDot) {
      parts.push('<span class="unifi-face-led-dot"></span>');
    }
    if (band?.print) {
      parts.push(`<span class="unifi-face-print">${escapeHtml(band.print)}</span>`);
    }
    if (band?.vents) {
      const ventClass = band.perforated ? "unifi-face-vent unifi-face-vent-perforated" : "unifi-face-vent";
      const vents = Array.from({ length: band.vents }, () => `<span class="${ventClass}"></span>`).join("");
      parts.push(`<span class="unifi-face-vents" style="--unifi-vent-count: ${Number(band.vents)}">${vents}</span>`);
    }
    if (band?.columnStrips) {
      const strips = unifiFaceColumnLabels(layoutRows, null, slotLabelFor)
        .map((label) => `<span class="unifi-face-column-strip" data-column-label="${escapeHtml(label)}"><span class="unifi-face-vent"></span><span class="unifi-face-column-label">${escapeHtml(label)}</span></span>`)
        .join("");
      parts.push(`<span class="unifi-face-column-strips">${strips}</span>`);
    }
    if (band?.reset) {
      parts.push('<span class="unifi-face-reset"><span class="unifi-face-reset-hole"></span>RESET</span>');
    }
    if (band?.accessoryPort) {
      parts.push('<span class="unifi-face-accessory-port"></span>');
    }
    element.innerHTML = parts.join("");
    return element;
  }

  function buildUnifiFaceRowStrip(layoutRows, rowIndex, slotLabelFor = null) {
    const element = document.createElement("div");
    element.className = "unifi-face-row-strip";
    element.setAttribute("aria-hidden", "true");
    element.innerHTML = unifiFaceColumnLabels(layoutRows, [rowIndex, rowIndex + 1], slotLabelFor)
      .map((label) => `<span class="unifi-face-row-strip-label" data-column-label="${escapeHtml(label)}">${escapeHtml(label)}</span>`)
      .join("");
    return element;
  }

  function buildUnifiFaceRackHandle(side) {
    const element = document.createElement("div");
    element.className = `unifi-face-rack-handle unifi-face-rack-handle-${side}`;
    element.setAttribute("aria-hidden", "true");
    return element;
  }

  function buildUnifiFaceDecor(decor) {
    const element = document.createElement("div");
    element.className = `unifi-face-decor unifi-face-${decor.kind}`;
    element.setAttribute("aria-hidden", "true");
    if (decor.kind === "touchscreen") {
      element.setAttribute("title", "Touchscreen (not a bay)");
      element.innerHTML = `
        <span class="unifi-face-screen">
          <span class="unifi-face-screen-icon"></span>
          <span class="unifi-face-screen-icon"></span>
          <span class="unifi-face-screen-icon"></span>
          <span class="unifi-face-screen-icon"></span>
          <span class="unifi-face-screen-button"></span>
        </span>
        <span class="unifi-face-print">${escapeHtml(decor.print || "")}</span>
      `;
    } else if (decor.kind === "ports") {
      element.setAttribute("title", "Network ports (not bays)");
      element.innerHTML = `
        <span class="unifi-face-port"><span class="unifi-face-port-rj45"><span class="unifi-face-port-led"></span></span><span class="unifi-face-port-label">1</span></span>
        <span class="unifi-face-port"><span class="unifi-face-port-sfp"></span><span class="unifi-face-port-status"></span><span class="unifi-face-port-label">2</span></span>
      `;
    }
    return element;
  }

  function renderUnifiFaceRows(layoutRows, spec, appendTile, target, slotLabelFor = null) {
    if (spec.handles) {
      target.appendChild(buildUnifiFaceRackHandle("left"));
    }
    if (spec.top) {
      target.appendChild(buildUnifiFaceBand("top", spec.top, layoutRows, slotLabelFor));
    }
    normalizeLayoutRows(layoutRows).forEach((row, rowIndex) => {
      const rowDecor = spec.rows?.[rowIndex] || null;
      const rowWrapper = document.createElement("div");
      rowWrapper.className = "slot-row";
      const rowSlots = document.createElement("div");
      rowSlots.className = "row-slots unifi-face-row";
      // A decorated row draws the decoration where the layout keeps its empty
      // cell; the layout itself, and every slot's index, are unchanged.
      const cells = rowDecor ? row.filter((slotValue) => Number.isInteger(slotValue)) : row;
      rowSlots.dataset.slotCount = String(cells.length);
      const tracks = [];
      if (rowDecor?.before) {
        rowSlots.appendChild(buildUnifiFaceDecor(rowDecor.before));
        tracks.push(`minmax(var(--unifi-decor-min, 0px), ${rowDecor.before.share}fr)`);
      }
      cells.forEach((slotValue) => {
        appendTile(rowSlots, slotValue);
        tracks.push("minmax(var(--unifi-bay-min, 0px), 1fr)");
      });
      if (rowDecor?.after) {
        rowSlots.appendChild(buildUnifiFaceDecor(rowDecor.after));
        tracks.push(`minmax(var(--unifi-decor-min, 0px), ${rowDecor.after.share}fr)`);
      }
      rowWrapper.appendChild(rowSlots);
      target.appendChild(rowWrapper);
      rowSlots.style.gridTemplateColumns = tracks.join(" ");
      if (spec.rowStrip && spec.rowStrip.after === rowIndex) {
        target.appendChild(buildUnifiFaceRowStrip(layoutRows, rowIndex, slotLabelFor));
      }
    });
    if (spec.bottom) {
      target.appendChild(buildUnifiFaceBand("bottom", spec.bottom, layoutRows, slotLabelFor));
    }
    if (spec.handles) {
      target.appendChild(buildUnifiFaceRackHandle("right"));
    }
  }

  function renderChassisRows(layoutRows, geometry, appendTile, target = grid, slotLabelFor = null) {
    const unifiFace = unifiFaceVariantSpec(geometry);
    if (unifiFace) {
      renderUnifiFaceRows(layoutRows, unifiFace, appendTile, target, slotLabelFor);
      return;
    }
    buildLayoutGridRows(layoutRows, geometry).forEach((layoutRow) => {
      const row = layoutRow.slots;
      const rowWrapper = document.createElement("div");
      rowWrapper.className = "slot-row";

      const rowSlots = document.createElement("div");
      rowSlots.className = "row-slots";
      rowSlots.dataset.slotCount = String(row.length);

      const rowGroups = layoutRow.groups;
      const isFlatTopLoaderGrouping = layoutRow.flatGrouped;
      const flatGroupBreakpoints = layoutRow.breakpoints;

      if (isFlatTopLoaderGrouping) {
        rowSlots.classList.add("row-slots-flat-grouped");
        row.forEach((slotValue, tileIndex) => {
          appendTile(rowSlots, slotValue, tileIndex, flatGroupBreakpoints);
          if (flatGroupBreakpoints.includes(tileIndex + 1)) {
            const divider = document.createElement("span");
            divider.className = "row-metal-divider";
            divider.setAttribute("aria-hidden", "true");
            rowSlots.appendChild(divider);
          }
        });
      } else {
        rowGroups.forEach((group) => {
          const rowGroup = document.createElement("div");
          rowGroup.className = "row-group";
          rowGroup.dataset.slotCount = String(group.length);
          rowGroup.style.setProperty("--group-columns", String(group.length));

          group.forEach((slotValue) => {
            appendTile(rowGroup, slotValue);
          });

          rowSlots.appendChild(rowGroup);
        });
      }

      rowWrapper.appendChild(rowSlots);
      target.appendChild(rowWrapper);
      rowSlots.style.gridTemplateColumns = isFlatTopLoaderGrouping
        ? flatGroupedColumnTemplate(row.length, flatGroupBreakpoints)
        : groupColumnTemplate(rowGroups, geometry?.layoutMode || "");
    });
  }

  function buildSelectionParams({ includeStorageView = false } = {}) {
    const params = new URLSearchParams();
    if (state.selectedSystemId) {
      params.set("system_id", state.selectedSystemId);
    }
    const liveEnclosureId = currentLiveEnclosureId();
    if (liveEnclosureId) {
      params.set("enclosure_id", liveEnclosureId);
    }
    if (includeStorageView && state.selectedStorageViewRuntimeId) {
      params.set("storage_view_id", state.selectedStorageViewRuntimeId);
    }
    return params;
  }

  function buildScopedUrl(url, extraParams = null) {
    const trustedBase = new URL("/", window.location.origin);
    const target = new URL(String(url), trustedBase);
    if (target.origin !== trustedBase.origin) {
      throw new TypeError("Scoped URLs must remain same-origin internal targets.");
    }
    const params = new URLSearchParams(target.search);
    if (extraParams) {
      new URLSearchParams(extraParams).forEach((value, key) => params.set(key, value));
    }
    params.delete("system_id");
    params.delete("enclosure_id");
    buildSelectionParams().forEach((value, key) => params.set(key, value));
    target.search = params.toString();
    return `${target.pathname}${target.search}${target.hash}`;
  }

  function updateSasFabricViewLink() {
    if (!sasFabricViewLink) {
      return;
    }
    const baseUrl = String(bootstrap.sasFabricViewUrl || sasFabricViewLink.getAttribute("href") || "/sas-fabric");
    sasFabricViewLink.href = state.snapshotMode ? baseUrl : buildScopedUrl(baseUrl);
  }

  function openSasFabricPanel() {
    state.sasFabric.open = true;
    state.sasFabric.selectionCleared = false;
    if (Number.isInteger(state.selectedSlot)) {
      syncSasFabricTraceToSlot(sasFabricBayForViewSlot(state.selectedSlot));
    }
    renderAll();
    if (sasFabricPanel) {
      sasFabricPanel.scrollIntoView({ behavior: "smooth", block: "start" });
    }
    if (!state.snapshotMode) {
      void fetchSasFabric(false, true);
    }
  }

  function sasFabricList(value) {
    return Array.isArray(value) ? value : [];
  }

  function sasFabricClassToken(value) {
    return String(value || "unknown").toLowerCase().replace(/[^a-z0-9_-]+/g, "-");
  }

  function sasFabricScopeKey() {
    return buildSelectionParams().toString() || "default";
  }

  function resetSasFabricData(keepSelection = false) {
    state.sasFabric.loading = false;
    state.sasFabric.error = null;
    state.sasFabric.data = null;
    state.sasFabric.scopeKey = null;
    state.sasFabric.pendingScopeKey = null;
    state.sasFabric.requestToken += 1;
    if (!keepSelection || (String(state.sasFabric.selectedTraceId).startsWith("bay:")
      && sasFabricBayForViewSlot(state.selectedSlot) === null)) {
      state.sasFabric.selectedTraceId = null;
      state.sasFabric.selectedNodeId = null;
      state.sasFabric.selectionCleared = false;
      state.sasFabric.expandedSlotLists = {};
    }
  }

  function sasFabricNodeMap(fabric = state.sasFabric.data) {
    return new Map(sasFabricList(fabric?.nodes).map((node) => [node.id, node]));
  }

  function sasFabricTraceMap(fabric = state.sasFabric.data) {
    return new Map(sasFabricList(fabric?.traces).map((trace) => [trace.id, trace]));
  }

  function sasFabricTraceById(traceId, fabric = state.sasFabric.data) {
    if (!traceId) {
      return null;
    }
    return sasFabricTraceMap(fabric).get(traceId) || null;
  }

  function sasFabricNodeById(nodeId, fabric = state.sasFabric.data) {
    if (!nodeId) {
      return null;
    }
    return sasFabricNodeMap(fabric).get(nodeId) || null;
  }

  function sasFabricDisplayLabel(item) {
    return item?.display_label || item?.alias || item?.label || item?.name || item?.id || "";
  }

  function sasFabricSortedSlots(slots) {
    return Array.from(new Set(sasFabricList(slots)
      .map((slot) => Number(slot))
      .filter((slot) => Number.isInteger(slot))))
      .sort((left, right) => left - right);
  }

  function sasFabricSlotsOverlap(left, right) {
    const rightSet = right instanceof Set ? right : new Set(sasFabricSortedSlots(right));
    return sasFabricSortedSlots(left).some((slot) => rightSet.has(slot));
  }

  function defaultSasFabricTraceId(fabric = state.sasFabric.data) {
    if (state.sasFabric.selectionCleared || !Number.isInteger(state.selectedSlot)) {
      return null;
    }
    const bayNumber = sasFabricBayForViewSlot(state.selectedSlot);
    if (bayNumber === null) {
      return null;
    }
    const traces = sasFabricList(fabric?.traces);
    const bayTraceId = `bay:${bayNumber}`;
    return traces.some((trace) => trace.id === bayTraceId) ? bayTraceId : null;
  }

  function resolveSasFabricTraceId(traceId, fabric = state.sasFabric.data) {
    if (traceId && sasFabricTraceById(traceId, fabric)) {
      return traceId;
    }
    return defaultSasFabricTraceId(fabric);
  }

  function selectedSasFabricTrace() {
    return sasFabricTraceById(state.sasFabric.selectedTraceId);
  }

  function selectedSasFabricNode() {
    return sasFabricNodeById(state.sasFabric.selectedNodeId);
  }

  function sasFabricSelectedSlotSet() {
    if (!state.sasFabric.open) {
      return new Set();
    }
    const trace = selectedSasFabricTrace();
    if (trace) {
      return new Set(sasFabricSortedSlots(trace.slots));
    }
    const node = selectedSasFabricNode();
    if (node) {
      return new Set(sasFabricSortedSlots(node.related_slots));
    }
    return new Set();
  }

  // Takes a physical bay number, or null for a selected slot with no bay (a
  // storage-view slot off the SAS fabric), which clears any bay trace.
  function syncSasFabricTraceToSlot(bayNumber) {
    state.sasFabric.selectionCleared = false;
    if (!state.sasFabric.data) {
      return;
    }
    const traceId = Number.isInteger(bayNumber) ? `bay:${bayNumber}` : null;
    state.sasFabric.selectedTraceId = traceId && sasFabricTraceById(traceId) ? traceId : null;
    state.sasFabric.selectedNodeId = null;
  }

  function clearSasFabricBaySelection() {
    const trace = selectedSasFabricTrace();
    if (trace?.kind === "bay") {
      state.sasFabric.selectedTraceId = null;
      state.sasFabric.selectedNodeId = null;
      state.sasFabric.selectionCleared = true;
    }
  }

  function clearSasFabricSelection() {
    const trace = selectedSasFabricTrace();
    if (!trace && !selectedSasFabricNode()) {
      return false;
    }
    if (trace?.kind === "bay" && state.selectedSlot !== null) {
      return clearSelectedSlot();
    }
    state.sasFabric.selectedTraceId = null;
    state.sasFabric.selectedNodeId = null;
    state.sasFabric.selectionCleared = true;
    renderAll();
    return true;
  }

  function sasFabricEscapeClearBlocked(event) {
    if (event.target?.closest?.("input, textarea, select, [contenteditable='true']")) {
      return true;
    }
    if (enclosureAliasForm && !enclosureAliasForm.classList.contains("hidden")) {
      return true;
    }
    return Boolean(document.querySelector("dialog[open]"));
  }

  function selectSasFabricTrace(traceId, { syncSlot = true } = {}) {
    const trace = sasFabricTraceById(traceId);
    if (!trace) {
      return false;
    }
    if (state.sasFabric.selectedTraceId === trace.id && !state.sasFabric.selectedNodeId) {
      return clearSasFabricSelection();
    }
    const slots = sasFabricSortedSlots(trace.slots);
    const nextSlot = syncSlot && trace.kind === "bay" && slots.length === 1
      ? slots[0]
      : null;
    if (nextSlot !== null && nextSlot !== state.selectedSlot && !confirmMappingDraftDiscard()) {
      return false;
    }
    state.sasFabric.selectedTraceId = trace.id;
    state.sasFabric.selectedNodeId = null;
    state.sasFabric.selectionCleared = false;
    if (nextSlot !== null) {
      state.selectedSlot = nextSlot;
      state.history.panelError = null;
    }
    renderAll();
    return true;
  }

  function selectSasFabricNode(nodeId) {
    if (!sasFabricNodeById(nodeId)) {
      return false;
    }
    if (state.sasFabric.selectedNodeId === nodeId && !state.sasFabric.selectedTraceId) {
      return clearSasFabricSelection();
    }
    state.sasFabric.selectedNodeId = nodeId;
    state.sasFabric.selectedTraceId = null;
    state.sasFabric.selectionCleared = false;
    renderAll();
    return true;
  }

  // Fabric bays belong to the rendered enclosure snapshot, not the storage
  // view's backing enclosure (inventory candidates may come from other shelves).
  // Unknown or ambiguous physical identity must not select a view slot.
  function sasFabricViewSlotForBay(bayNumber) {
    const storageView = getSelectedStorageViewRuntime();
    if (!storageView) {
      return bayNumber;
    }
    const enclosureId = state.snapshot?.selected_enclosure_id;
    if (typeof enclosureId !== "string" || !enclosureId.trim()) return null;
    const slots = sasFabricList(storageView.slots);
    const matches = [];
    for (const slot of slots) {
      if (slot?.snapshot_slot !== bayNumber) continue;
      if (storageViewSlotIsManualOnly(slot)) return null;
      // Only snapshot-produced rows have view-level enclosure provenance.
      // Never borrow that identity for an inventory candidate lacking metadata.
      const slotEnclosureId = slot.snapshot_enclosure_id ?? (
        storageView.source === "selected_enclosure_snapshot" && slot.source === "snapshot_slot"
          ? storageView.backing_enclosure_id : null
      );
      if (typeof slotEnclosureId !== "string" || !slotEnclosureId.trim()) return null;
      // A withheld slot's old link must not claim the disk now in that bay.
      if (slotEnclosureId === enclosureId
        && (!state.storageViewsOutdated || getLiveBackedStorageViewSlot(storageView, slot))) matches.push(slot);
    }
    if (matches.length !== 1) return null;
    const slotIndex = matches[0].slot_index;
    return Number.isInteger(slotIndex) && slots.filter((slot) => slot?.slot_index === slotIndex).length === 1
      ? slotIndex : null;
  }

  // The inverse of sasFabricViewSlotForBay (#1166). While a storage view is
  // selected, state.selectedSlot is a view slot_index, never a bay number.
  // Return the enclosure bay backing that view slot, or null when it has none
  // (NVMe carrier, M.2, SATADOM) or its bay identity is unknown or ambiguous.
  function sasFabricBayForViewSlot(slotNumber) {
    if (!Number.isInteger(slotNumber)) {
      return null;
    }
    const storageView = getSelectedStorageViewRuntime();
    if (!storageView) {
      return slotNumber;
    }
    const matches = sasFabricList(storageView.slots).filter((slot) => slot?.slot_index === slotNumber);
    const bayNumber = matches.length === 1 ? matches[0].snapshot_slot : null;
    // Round-trip through the chip direction so both apply the same identity rules.
    return Number.isInteger(bayNumber) && sasFabricViewSlotForBay(bayNumber) === slotNumber ? bayNumber : null;
  }

  // Explains an empty Connections selection for a view slot with no bay.
  function sasFabricViewSlotNote() {
    if (!getSelectedStorageViewRuntime() || !Number.isInteger(state.selectedSlot)
      || sasFabricBayForViewSlot(state.selectedSlot) !== null) {
      return "";
    }
    const slot = getSelectedStorageViewRuntimeSlot(state.selectedSlot);
    if (!slot) {
      return "";
    }
    if (state.storageViewsOutdated) return "Storage view not yet verified.";
    if (!slot.device_name && slotOccupancy(slot) !== "present") {
      return slotOccupancy(slot) === "unknown" ? "Whether this slot holds a disk is not known." : "This slot is empty.";
    }
    const name = slot.device_name || `Slot ${slot.slot_label ?? state.selectedSlot}`;
    // Runtime slots carry bus, not the inventory record's raw.transport.
    // SATA alone is not off-fabric evidence: it can sit behind a SAS expander.
    const bus = String(slot.bus || "").trim().toLowerCase();
    const nvme = bus === "nvme" || bus === "pcie"
      || ((!bus || bus === "unknown") && /^(?:nvd\d+|nvme\d+(?:n\d+)?)$/.test(slot.device_name || ""));
    const satadom = bus === "sata" && getSelectedStorageViewRuntime().template_id === "satadom-pair-2";
    if (!slot.sas_address && !slot.attached_sas_address && (nvme || satadom)) {
      return `${name} is not on the SAS fabric, so no bay path is shown.`;
    }
    return `No enclosure bay is mapped for ${name}, so no bay path is shown.`;
  }

  // Topology pills name physical bays of the rendered snapshot; select the
  // view slot that bay backs while a storage view is selected.
  function selectSlotForBay(bayNumber) {
    if (!Number.isInteger(bayNumber)) {
      return false;
    }
    const viewSlot = sasFabricViewSlotForBay(bayNumber);
    return viewSlot === null ? false : selectSlot(viewSlot, { sasFabricSlot: bayNumber });
  }

  function selectSasFabricSlot(slotNumber) {
    if (!Number.isInteger(slotNumber)) {
      return false;
    }
    if (state.sasFabric?.selectedTraceId === `bay:${slotNumber}` && !state.sasFabric.selectedNodeId) {
      return clearSasFabricSelection();
    }
    const viewSlot = sasFabricViewSlotForBay(slotNumber);
    if (viewSlot === null) {
      return false;
    }
    return selectSlot(viewSlot, { sasFabricSlot: slotNumber });
  }

  function sasFabricSelectionTouchesNode(nodeId) {
    const trace = selectedSasFabricTrace();
    if (trace && sasFabricList(trace.node_ids).includes(nodeId)) {
      return true;
    }
    return state.sasFabric.selectedNodeId === nodeId;
  }

  function sasFabricSelectionTouchesSlots(slots) {
    const selectedSlots = sasFabricSelectedSlotSet();
    return selectedSlots.size > 0 && sasFabricSlotsOverlap(slots, selectedSlots);
  }

  function formatSasFabricKind(kind) {
    return String(kind || "item")
      .replace(/-/g, " ")
      .replace(/\b\w/g, (letter) => letter.toUpperCase())
      .replace("Mpr", "MPR")
      .replace("Ses", "SES");
  }

  // A count is a measurement only when its read was whole; the CORE payload
  // says which controller-side counts were not read (`raw.controller_read`).
  // fabricCountState and the body of sasFabricCountPhrase are textual twins
  // of fabricCountState and fabricCountPhrase on the Storage Fabric page
  // (sas_fabric_view.js); tests/js/main_fabric_unreported_counts.test.js
  // keeps them identical. A CORE count whose completeness is not reported
  // says so instead of reading as a plain number.
  function fabricCountState(fabric, domain) {
    const counts = fabric?.raw?.controller_read?.counts;
    const core = fabric?.platform === "core" || fabric?.raw?.fabric_kind === "core_mpr";
    if (!counts || typeof counts !== "object") return core ? "unknown" : "complete";
    const value = counts[domain];
    if (value === undefined || value === null) return "unknown";
    return value === "complete" || value === "partial" ? value : "not_read";
  }

  function sasFabricCountPhrase(fabric, domain, count, noun) {
    const readState = fabricCountState(fabric, domain);
    const plural = `${noun}s`;
    if (readState === "complete") return `${count} ${count === 1 ? noun : plural}`;
    if (readState === "unknown") return count > 0 ? `${count} ${count === 1 ? noun : plural}, completeness not reported` : `${plural} not reported`;
    return readState === "partial" && count > 0 ? `at least ${count} ${count === 1 ? noun : plural}` : `${plural} not read`;
  }

  // Unread controller data is not a report of no controllers, and neither is
  // a CORE read that does not report whether its controller count is whole.
  function sasFabricNoControllerText(fabric, storagePayload) {
    if (storagePayload) {
      return { meta: "No storage sources reported", message: "No storage source rows are available yet." };
    }
    if (fabricCountState(fabric, "controllers") === "unknown") {
      return {
        meta: "HBA controllers not reported",
        message: "Controller data did not say whether it was read whole. Check the SSH setup for this system in the admin console.",
        inventoryNotice: "Not attached to a controller. Whether the controller data was read whole was not reported, so these come from the inventory.",
      };
    }
    if (sasFabricCountPhrase(fabric, "controllers", 0, "controller") !== "0 controllers") {
      return {
        meta: "HBA controllers not read",
        message: "Controller data could not be read. Check the SSH setup for this system in the admin console.",
        inventoryNotice: "Not attached to a controller. Controller data could not be read, so these come from the inventory.",
      };
    }
    return {
      meta: "No HBA controllers reported",
      message: "No controllers were reported. Check the SSH setup for this system in the admin console.",
      inventoryNotice: "Not attached to a controller. No controllers were reported, so these come from the inventory.",
    };
  }

  function sasFabricCountSummary(fabric) {
    return [
      sasFabricCountPhrase(fabric, "controllers", sasFabricList(fabric.controllers).length, "source"),
      sasFabricCountPhrase(fabric, "paths", sasFabricList(fabric.paths).length, "path"),
      sasFabricCountPhrase(fabric, "expanders", sasFabricList(fabric.expanders).length, "expander"),
      sasFabricCountPhrase(fabric, "enclosures", sasFabricList(fabric.enclosures).length, "enclosure"),
      `${sasFabricList(fabric.traces).length} ${sasFabricList(fabric.traces).length === 1 ? "trace" : "traces"}`,
    ].join(" / ");
  }

  function isStorageFabricPayload(fabric = state.sasFabric.data) {
    const kind = String(fabric?.raw?.fabric_kind || "");
    return fabric?.raw?.fabric_domain === "storage_fabric"
      || kind === "linux_ses"
      || kind.startsWith("storage_")
      || (fabric?.platform && fabric.platform !== "core");
  }

  function formatSasFabricSlots(slots, limit = 24) {
    const sorted = sasFabricSortedSlots(slots);
    if (!sorted.length) {
      return "n/a";
    }
    const visible = sorted.slice(0, limit).map(formatSlotLabel).join(", ");
    return sorted.length > limit ? `${visible}, +${sorted.length - limit}` : visible;
  }

  function sasFabricListExpanded(expandKey) {
    return Boolean(expandKey && state.sasFabric.expandedSlotLists[expandKey]);
  }

  // The "+N" / "Show fewer" toggle for a capped list (#914). Callers render it
  // as a sibling of the list's own buttons, never inside one.
  function renderSasFabricExpandToggle(expandKey, hiddenCount) {
    const expanded = sasFabricListExpanded(expandKey);
    return `<button type="button" class="sas-fabric-slot-overflow" data-sas-fabric-expand-slots="${escapeHtml(expandKey)}" aria-expanded="${expanded ? "true" : "false"}">${expanded ? "Show fewer" : `+${hiddenCount}`}</button>`;
  }

  function toggleSasFabricSlotList(expandKey) {
    if (!expandKey) {
      return;
    }
    state.sasFabric.expandedSlotLists[expandKey] = !state.sasFabric.expandedSlotLists[expandKey];
    renderAll();
    // The re-render replaced the toggle; keep keyboard focus on its successor.
    const successor = Array.from(sasFabricPanel?.querySelectorAll("[data-sas-fabric-expand-slots]") || [])
      .find((element) => element.dataset.sasFabricExpandSlots === expandKey);
    successor?.focus({ preventScroll: true });
  }

  function formatSasFabricValue(value) {
    if (value === null || value === undefined || value === "") {
      return "n/a";
    }
    if (typeof value === "boolean") {
      return value ? "yes" : "no";
    }
    if (Array.isArray(value)) {
      const values = value.filter((entry) => entry !== null && entry !== undefined && entry !== "");
      if (!values.length) {
        return "n/a";
      }
      if (values.every((entry) => typeof entry !== "object")) {
        return values.join(", ");
      }
      return `${values.length} record${values.length === 1 ? "" : "s"}`;
    }
    if (typeof value === "object") {
      const entries = Object.entries(value)
        .filter(([key, entryValue]) => (
          !["top_findings", "primary_fault", "recent_events", "decoded_records", "event_table"].includes(key)
          && entryValue !== null
          && entryValue !== undefined
          && entryValue !== ""
        ));
      return entries.length
        ? entries.map(([key, entryValue]) => `${key}: ${formatSasFabricValue(entryValue)}`).join(", ")
        : "n/a";
    }
    return String(value);
  }

  // A metric the producer lists in `not_read` was not read: say so, never omit it or show 0.
  function sasFabricMetricRows(metrics, labels = {}) {
    const notRead = new Set(sasFabricList(metrics?.not_read));
    return Object.entries(metrics || {})
      .filter(([key, value]) => notRead.has(key) || (value !== null && value !== undefined && value !== "" && !Array.isArray(value)))
      .slice(0, 8)
      .map(([key, value]) => kvRow(labels[key] || key.replace(/_/g, " "), notRead.has(key) ? "not read" : formatSasFabricValue(value)))
      .join("");
  }

  function sasFabricNodeMeta(node, fallback = {}) {
    const metrics = node?.metrics || {};
    const parts = [
      fallback.pcie_slot || metrics.pcie_slot || node?.raw?.pcie_slot,
      fallback.board || metrics.board,
      metrics.temperature ? `temp ${metrics.temperature}` : null,
      metrics.firmware ? `fw ${metrics.firmware}` : null,
      metrics.linked_phys ? `${metrics.linked_phys}/${metrics.num_phys || "?"} phys` : null,
      fallback.count ? `${fallback.count} ${Number(fallback.count) === 1 ? "bay" : "bays"}` : null,
    ].filter(Boolean);
    return parts.join(" / ");
  }

  function sasFabricItemClasses({ selected = false, related = false, status = "", extra = "" } = {}) {
    return [
      "sas-fabric-item",
      status ? `status-${sasFabricClassToken(status)}` : "",
      selected ? "is-selected" : "",
      related ? "is-related" : "",
      extra,
    ].filter(Boolean).join(" ");
  }

  function renderSasFabricNodeButton(node, { label = null, meta = null, extra = "" } = {}) {
    if (!node) {
      return "";
    }
    const selected = state.sasFabric.selectedNodeId === node.id;
    const related = sasFabricSelectionTouchesNode(node.id) || sasFabricSelectionTouchesSlots(node.related_slots);
    const displayLabel = label || sasFabricDisplayLabel(node) || node.id;
    const displayMeta = meta || sasFabricNodeMeta(node) || formatSasFabricKind(node.kind);
    return `
      <button type="button" class="${sasFabricItemClasses({ selected, related, status: node.status, extra })}" data-sas-fabric-node="${escapeHtml(node.id)}" title="${escapeHtml(`${displayLabel}\n${displayMeta}`)}">
        <span class="sas-fabric-item-label">${escapeHtml(displayLabel)}</span>
        <span class="sas-fabric-item-meta">${escapeHtml(displayMeta)}</span>
      </button>
    `;
  }

  function renderSasFabricPathButton(path) {
    const trace = sasFabricTraceById(path.id);
    const selectedTrace = selectedSasFabricTrace();
    const selected = selectedTrace?.id === path.id;
    const related = Boolean(selectedTrace?.node_ids?.includes(path.id)) || sasFabricSelectionTouchesSlots(path.slots);
    const stateName = path.state || trace?.metrics?.state || "unknown";
    const slots = sasFabricSortedSlots(path.slots || trace?.slots);
    const label = sasFabricDisplayLabel(path) || `${path.controller || "path"} ${stateName}`;
    return `
      <button type="button" class="${sasFabricItemClasses({ selected, related, status: stateName, extra: "sas-fabric-path-card" })}" data-sas-fabric-trace="${escapeHtml(path.id)}" title="${escapeHtml(label)}">
        <span class="sas-fabric-item-label">${escapeHtml(label)}</span>
        <span class="sas-fabric-item-meta">${escapeHtml(`${label.toLowerCase().split(/[^a-z]+/).includes(stateName.toLowerCase()) ? "" : `${stateName} / `}${path.count || slots.length || 0} bay${(path.count || slots.length) === 1 ? "" : "s"} affected`)}</span>
        <span class="sas-fabric-item-slots">${escapeHtml(formatSasFabricSlots(slots, slots.length))}</span>
      </button>
    `;
  }

  function renderSasFabricFlatBayChips(sorted, selectedSlots, limit, expandKey = null) {
    const capped = Boolean(expandKey) && sorted.length > limit;
    const visible = capped && !sasFabricListExpanded(expandKey) ? sorted.slice(0, limit) : sorted;
    const chips = visible.map((slotNumber) => {
      const viewSlot = sasFabricViewSlotForBay(slotNumber);
      const selected = selectedSlots.has(slotNumber) || (viewSlot !== null && state.selectedSlot === viewSlot);
      return `<button type="button" class="sas-fabric-bay-chip${selected ? " is-selected" : ""}" data-sas-fabric-slot="${slotNumber}">${escapeHtml(formatSlotLabel(slotNumber))}</button>`;
    }).join("");
    return `${chips}${capped ? renderSasFabricExpandToggle(expandKey, sorted.length - limit) : ""}`;
  }

  function sasFabricBayGridCell(slotNumber, impactedSlots, selectedSlots, slotsByNumber) {
    if (!Number.isInteger(slotNumber)) {
      return '<span class="sas-fabric-bay-gap" aria-hidden="true"></span>';
    }
    const label = escapeHtml(formatSlotLabel(slotNumber));
    if (impactedSlots.has(slotNumber)) {
      const viewSlot = sasFabricViewSlotForBay(slotNumber);
      const selected = selectedSlots.has(slotNumber) || (viewSlot !== null && state.selectedSlot === viewSlot);
      return `<button type="button" class="sas-fabric-bay-chip${selected ? " is-selected" : ""}" data-sas-fabric-slot="${slotNumber}">${label}</button>`;
    }
    const slot = slotsByNumber.get(slotNumber);
    const populated = Boolean(slot) && String(slot.state || "").toLowerCase() !== "empty";
    return `<span class="sas-fabric-bay-chip ${populated ? "is-outside" : "is-empty"}" title="${label}">${label}</span>`;
  }

  function sasFabricEnclosureLabel(fabric) {
    const id = fabric?.selected_enclosure_id || state.snapshot.selected_enclosure_id || "";
    const match = sasFabricList(state.snapshot.enclosures).find((entry) => entry?.id === id);
    return fabric?.selected_enclosure_label || match?.label || state.snapshot.selected_enclosure_label || id || "";
  }

  // Without bay data, a slot number only counts the disks of the system.
  function sasFabricBaysAreVirtual() {
    return sasFabricList(state.snapshot.slots).some((slot) => slot?.physical_location_known === false);
  }

  // The enclosure grid with affected bays lit: same rows, groups and gaps as
  // the Enclosure tab. `limit` caps only the flat no-layout fallback.
  function renderSasFabricBayChips(slots, limit = 60, expandKey = null) {
    const sorted = sasFabricSortedSlots(slots);
    if (!sorted.length) {
      return '<span class="sas-fabric-empty-note">No mapped bays</span>';
    }
    const selectedSlots = sasFabricSelectedSlotSet();
    // Fabric slots are physical bays; a storage view numbers its own slots, so
    // draw the layout of the backing enclosure while a view is selected.
    const storageView = getSelectedStorageViewRuntime();
    const viewProfile = storageView ? (state.snapshot.selected_profile || null) : buildViewProfile();
    const layoutRows = storageView ? (state.layoutRows || []) : activeLayoutRows();
    const geometry = buildChassisGeometry(viewProfile, layoutRows);
    const gridRows = buildLayoutGridRows(layoutRows, geometry);
    if (!gridRows.length) {
      return `${renderSasFabricFlatBayChips(sorted, selectedSlots, limit, expandKey)}<span class="sas-fabric-bay-layout-note">No enclosure layout for this view; bays are listed in bay order.</span>`;
    }
    const impactedSlots = new Set(sorted);
    const slotsByNumber = new Map(sasFabricList(state.snapshot.slots).map((slot) => [slot.slot, slot]));
    const rowsMarkup = gridRows.map((layoutRow) => {
      const groups = layoutRow.groups.map((group) => `
        <div class="sas-fabric-bay-group" style="--sas-fabric-bay-columns: ${group.length}">
          ${group.map((slotNumber) => sasFabricBayGridCell(slotNumber, impactedSlots, selectedSlots, slotsByNumber)).join("")}
        </div>
      `).join('<span class="sas-fabric-bay-divider" aria-hidden="true"></span>');
      return `<div class="sas-fabric-bay-row">${groups}</div>`;
    }).join("");
    // Mirrors app/static/style.css: .sas-fabric-bay-group / top-loader group gap (2/4px),
    // .sas-fabric-bay-row gap (4/7px), .sas-fabric-bay-divider (2px), and .sas-fabric-lane chrome (26px).
    const topLoader = String(geometry.layoutMode || "").startsWith("top-loader");
    const groupGap = topLoader ? 2 : 4;
    const rowGap = topLoader ? 4 : 7;
    let maxColumns = 0;
    let maxLabelChars = 2;
    gridRows.forEach((layoutRow) => {
      maxColumns = Math.max(maxColumns, layoutRow.slots.length);
      layoutRow.slots.forEach((slotNumber) => {
        if (Number.isInteger(slotNumber)) {
          maxLabelChars = Math.max(maxLabelChars, formatSlotLabel(slotNumber).length);
        }
      });
    });
    const chipMin = maxLabelChars >= 3 ? Math.max(30, maxLabelChars * 8 + 6) : 24;
    let maxRowMin = 0;
    gridRows.forEach((layoutRow) => {
      const columns = layoutRow.slots.length;
      const dividers = Math.max(layoutRow.groups.length - 1, 0);
      const internalGaps = Math.max(columns - layoutRow.groups.length, 0);
      const rowMin = columns * chipMin + internalGaps * groupGap + dividers * (rowGap * 2 + 2);
      maxRowMin = Math.max(maxRowMin, rowMin);
    });
    const laneMin = Math.max(250, maxRowMin + 26);
    const rawEdgeLabel = viewProfile?.edgeLabel || viewProfile?.edge_label || "System front";
    const enclosureName = storageView && !sasFabricBaysAreVirtual() ? sasFabricEnclosureLabel(state.sasFabric?.data) : "";
    const edgeLabel = enclosureName ? `${enclosureName} — ${rawEdgeLabel}` : rawEdgeLabel;
    return `
      <div class="sas-fabric-bay-layout" data-layout-mode="${escapeHtml(geometry.layoutMode)}" data-latch-edge="${escapeHtml(geometry.latchEdge)}" data-bay-columns="${maxColumns}" style="--sas-chip-min: ${chipMin}px; --sas-lane-min: ${laneMin}px">
        ${rowsMarkup}
        <span class="sas-fabric-bay-edge-label">${escapeHtml(edgeLabel)}</span>
      </div>
    `;
  }

  function renderSasFabricCompactNodes(nodes, limit = 8, expandKey = null, emptyText = "No objects reported") {
    const all = sasFabricList(nodes);
    if (!all.length) {
      return `<span class="sas-fabric-empty-note">${escapeHtml(emptyText)}</span>`;
    }
    // Without a key there is no toggle to reach the rest, so show every node.
    const capped = Boolean(expandKey) && all.length > limit;
    const visible = capped && !sasFabricListExpanded(expandKey) ? all.slice(0, limit) : all;
    const buttons = visible.map((node) => renderSasFabricNodeButton(node, { meta: sasFabricNodeMeta(node) || node.raw_id || formatSasFabricKind(node.kind), extra: "sas-fabric-compact-node" })).join("");
    return `${buttons}${capped ? renderSasFabricExpandToggle(expandKey, all.length - limit) : ""}`;
  }

  // An empty lane list is "No objects reported" only when that list was read.
  function sasFabricLaneListEmptyText(fabric, controllerName, listName) {
    const read = fabric?.raw?.controller_read;
    if (!read) return "No objects reported";
    const state = read.lists?.[controllerName]?.[listName];
    return state === "read" || state === "empty" ? "No objects reported" : "Not read";
  }

  // Bays the CORE inventory knows, whether or not a controller read claims
  // them (same source as inventoryBaySlots on the Storage Fabric page).
  function sasFabricInventoryBaySlots(fabric) {
    return sasFabricSortedSlots(sasFabricList(fabric?.nodes)
      .filter((node) => node.kind === "bay")
      .flatMap((node) => sasFabricList(node.related_slots)));
  }

  // Twins of fabricCountsIncomplete / fabricCountsUnvouched on the Storage
  // Fabric page: some count marked partial or not read, or any count not
  // reported complete.
  function sasFabricCountsIncomplete(fabric) {
    return ["controllers", "paths", "expanders", "enclosures"].some((domain) => !["complete", "unknown"].includes(fabricCountState(fabric, domain)))
      || Number(fabric?.raw?.controller_read?.unread_phy_tables) > 0;
  }

  function sasFabricCountsUnvouched(fabric) {
    return sasFabricCountsIncomplete(fabric)
      || ["controllers", "paths", "expanders", "enclosures"].some((domain) => fabricCountState(fabric, domain) === "unknown");
  }

  // Inventory bays drawn in their own explained group, never inside a
  // controller lane: inventory membership is not controller attachment.
  function renderSasFabricInventoryGroup(slots, notice) {
    return `
      <section class="sas-fabric-lane sas-fabric-inventory-lane">
        <div class="warning-item muted compact">${escapeHtml(notice)}</div>
        <div class="sas-fabric-stage">
          <div class="sas-fabric-stage-title">From Inventory</div>
          <div class="sas-fabric-bay-list">${renderSasFabricBayChips(slots, 72, "bays:inventory")}</div>
        </div>
      </section>
    `;
  }

  function renderSasFabricLane(controllerRecord, fabric, nodeMap, claimedSlots = null) {
    const storagePayload = isStorageFabricPayload(fabric);
    const linuxSas = fabric.raw?.fabric_kind === "linux_ses" && fabric.raw.sas_transport_available === true;
    // Twins of laneStages on the Storage Fabric page.
    const [controllerTitle, pathsTitle, expandersTitle, enclosuresTitle, baysTitle] = linuxSas
      ? ["HBA", "SAS Paths", "Expanders", "SG Enclosures", "Mapped Bays"]
      : storagePayload
        ? ["Source", "Storage Paths", "Transport Detail", "Enclosures / Views", "Mapped Bays"]
        : ["Controller", "Paths", "Expanders", "SES / MPR Enclosures", "Impacted Bays"];
    const controllerId = controllerRecord.id || `controller:${controllerRecord.name}`;
    const controllerNode = nodeMap.get(controllerId) || {
      id: controllerId,
      kind: "controller",
      label: controllerRecord.name || controllerId,
      status: controllerRecord.path_counts?.fail ? "degraded" : "online",
      related_slots: controllerRecord.related_slots || [],
      metrics: {
        temperature: controllerRecord.temperature,
        firmware: controllerRecord.firmware,
        path_counts: controllerRecord.path_counts,
      },
    };
    const controllerName = controllerRecord.name || sasFabricDisplayLabel(controllerNode) || controllerId.replace(/^controller:/, "");
    const paths = sasFabricList(fabric.paths)
      .filter((path) => path.controller === controllerName || path.id?.startsWith(`${controllerId.replace(/^controller:/, "path:")}:`));
    const expanders = sasFabricList(fabric.nodes)
      .filter((node) => node.kind === "expander" && node.controller_id === controllerId)
      .sort((left, right) => String(left.label).localeCompare(String(right.label)));
    const enclosures = sasFabricList(fabric.nodes)
      .filter((node) => ["mpr-enclosure", "ses-enclosure", "storage-enclosure"].includes(node.kind)
        && (node.controller_id === controllerId || (linuxSas && sasFabricList(node.raw?.controller_ids).includes(controllerId))))
      .sort((left, right) => String(left.label).localeCompare(String(right.label)));
    const slotSet = new Set(sasFabricSortedSlots(controllerRecord.related_slots || controllerNode.related_slots));
    paths.forEach((path) => sasFabricSortedSlots(path.slots).forEach((slot) => slotSet.add(slot)));
    expanders.forEach((node) => sasFabricSortedSlots(node.related_slots).forEach((slot) => slotSet.add(slot)));
    // A shelf that several HBAs reach lists the bays of all of them. This lane keeps the ones its own HBA reaches.
    const ownSlots = slotSet.size > 0;
    enclosures.filter((node) => node.controller_id === controllerId || !ownSlots)
      .forEach((node) => sasFabricSortedSlots(node.related_slots).forEach((slot) => slotSet.add(slot)));
    const laneSlots = Array.from(slotSet).sort((left, right) => left - right);
    laneSlots.forEach((slot) => claimedSlots?.add(slot));
    const laneRelated = sasFabricSelectionTouchesNode(controllerId) || sasFabricSelectionTouchesSlots(laneSlots);
    return `
      <section class="sas-fabric-lane${laneRelated ? " is-related" : ""}">
        <div class="sas-fabric-stage">
          <div class="sas-fabric-stage-title">${controllerTitle}</div>
          ${renderSasFabricNodeButton(controllerNode, {
            label: sasFabricDisplayLabel(controllerNode) || controllerName,
            meta: sasFabricNodeMeta(controllerNode, controllerRecord) || controllerRecord.device || (storagePayload && !linuxSas ? "storage source" : "HBA"),
            extra: "sas-fabric-controller-card",
          })}
        </div>
        <div class="sas-fabric-stage">
          <div class="sas-fabric-stage-title">${pathsTitle}</div>
          <div class="sas-fabric-path-list">
            ${paths.length ? paths.map(renderSasFabricPathButton).join("") : `<span class="sas-fabric-empty-note">${storagePayload ? "No storage paths reported" : "No multipath states reported"}</span>`}
          </div>
        </div>
        <div class="sas-fabric-stage">
          <div class="sas-fabric-stage-title">${expandersTitle}</div>
          <div class="sas-fabric-compact-list">${renderSasFabricCompactNodes(expanders, 6, `expanders:${controllerId}`, sasFabricLaneListEmptyText(fabric, controllerName, "expanders"))}</div>
        </div>
        <div class="sas-fabric-stage">
          <div class="sas-fabric-stage-title">${enclosuresTitle}</div>
          <div class="sas-fabric-compact-list">${renderSasFabricCompactNodes(enclosures, 6, `enclosures:${controllerId}`, sasFabricLaneListEmptyText(fabric, controllerName, "enclosures"))}</div>
        </div>
        <div class="sas-fabric-stage">
          <div class="sas-fabric-stage-title">${baysTitle}</div>
          <div class="sas-fabric-bay-list">${renderSasFabricBayChips(laneSlots, 72, `bays:${controllerId}`)}</div>
        </div>
      </section>
    `;
  }

  function renderSasFabricMap(fabric) {
    const storagePayload = isStorageFabricPayload(fabric);
    const nodeMap = sasFabricNodeMap(fabric);
    const hostNode = nodeMap.get("host") || {
      id: "host",
      kind: "host",
      label: fabric.system_label || fabric.system_id || "Host",
      metrics: { slot_count: sasFabricList(state.snapshot.slots).length },
    };
    const controllerRecords = sasFabricList(fabric.controllers).length
      ? sasFabricList(fabric.controllers)
      : sasFabricList(fabric.nodes).filter((node) => node.kind === "controller").map((node) => ({
        id: node.id,
        name: node.label,
        display_label: sasFabricDisplayLabel(node),
        alias: node.alias,
        related_slots: node.related_slots,
      }));
    const storageView = getSelectedStorageViewRuntime();
    const scopeEnclosure = storageView ? sasFabricEnclosureLabel(fabric) : "";
    const scopeNote = storageView
      ? `<div class="warning-item muted compact sas-fabric-enclosure-scope-note">${escapeHtml(`Showing ${sasFabricBaysAreVirtual() ? "the disks, not their bays, of" : "the bays of"} "${scopeEnclosure || "the enclosure behind it"}" while viewing "${storageView.label || storageView.id}".`)}</div>`
      : "";
    // CORE bays the inventory knows stay drawn when no controller read
    // claims them (same rule as the Storage Fabric page).
    const coreInventory = !storagePayload && fabric.platform === "core";
    if (!controllerRecords.length) {
      const { meta, message, inventoryNotice } = sasFabricNoControllerText(fabric, storagePayload);
      const inventorySlots = coreInventory ? sasFabricInventoryBaySlots(fabric) : [];
      return `
        ${scopeNote}
        <div class="sas-fabric-host-row">${renderSasFabricNodeButton(hostNode, { meta })}</div>
        <div class="warning-item muted compact">${message}</div>
        ${inventorySlots.length ? `<div class="sas-fabric-lane-grid">${renderSasFabricInventoryGroup(inventorySlots, inventoryNotice)}</div>` : ""}
      `;
    }
    const claimedSlots = new Set();
    const lanes = controllerRecords.map((controller) => renderSasFabricLane(controller, fabric, nodeMap, claimedSlots)).join("");
    const unattachedSlots = coreInventory && sasFabricCountsUnvouched(fabric)
      ? sasFabricInventoryBaySlots(fabric).filter((slot) => !claimedSlots.has(slot))
      : [];
    const unattachedReason = sasFabricCountsIncomplete(fabric)
      ? "Some controller data was not read"
      : "Whether the controller data was read whole was not reported";
    const unattached = unattachedSlots.length
      ? renderSasFabricInventoryGroup(unattachedSlots, `Not attached to a read controller. ${unattachedReason}, so these come from the inventory.`)
      : "";
    return `
      ${scopeNote}
      <div class="sas-fabric-host-row">
        ${renderSasFabricNodeButton(hostNode, {
          label: sasFabricDisplayLabel(hostNode) || "Host",
          meta: `${sasFabricCountPhrase(fabric, "controllers", controllerRecords.length, storagePayload ? "source" : "controller")} / ${sasFabricList(fabric.nodes).length} nodes`,
          extra: "sas-fabric-host-card",
        })}
      </div>
      <div class="sas-fabric-lane-grid">
        ${lanes}${unattached}
      </div>
    `;
  }

  function renderSasFabricTraceInspector(trace) {
    const nodeMap = sasFabricNodeMap();
    const pathStates = sasFabricList(trace.metrics?.path_states);
    const pathStateMarkup = pathStates.length
      ? `
        <div class="sas-fabric-inspector-section">
          <h4>Path Members</h4>
          <div class="sas-fabric-state-list">
            ${pathStates.map((pathState) => `
              <div class="sas-fabric-state-row status-${sasFabricClassToken(pathState.state)}">
                <span>${escapeHtml(pathState.controller_label || pathState.controller || "path")}</span>
                <strong>${escapeHtml(pathState.state || "unknown")}</strong>
                <small>${escapeHtml(pathState.device_name || "")}</small>
              </div>
            `).join("")}
          </div>
        </div>
      `
      : "";
    const nodes = sasFabricList(trace.node_ids).map((nodeId) => nodeMap.get(nodeId)).filter(Boolean);
    return `
      <div class="kv-grid">
        ${kvRow("Trace", sasFabricDisplayLabel(trace) || trace.id)}
        ${kvRow("Type", formatSasFabricKind(trace.kind))}
        ${kvRow("Slots", formatSasFabricSlots(trace.slots, 999))}
        ${sasFabricMetricRows(trace.metrics, { state: "State", count: "Affected bays", device_name: "Device", pool_name: "Pool", vdev_name: "Vdev" })}
        ${kvRow("Source", formatSasFabricValue(trace.evidence))}
      </div>
      ${pathStateMarkup}
      <div class="sas-fabric-inspector-section">
        <h4>Trace Nodes</h4>
        <div class="sas-fabric-compact-list">${renderSasFabricCompactNodes(nodes, 12, `trace-nodes:${trace.id}`)}</div>
      </div>
    `;
  }

  function renderSasFabricNodeInspector(node) {
    return `
      <div class="kv-grid">
        ${kvRow("Object", sasFabricDisplayLabel(node) || node.id)}
        ${kvRow("Type", formatSasFabricKind(node.kind))}
        ${kvRow("Status", node.status || "n/a")}
        ${kvRow("Reported ID", node.raw_id || "n/a", Boolean(node.raw_id))}
        ${kvRow("Slots", formatSasFabricSlots(node.related_slots, 999))}
        ${sasFabricMetricRows(node.metrics, { present: "Present", health: "Health", device_name: "Device", pool_name: "Pool", vdev_name: "Vdev", pcie_slot: "PCIe slot", pci_address: "PCI address", linked_phys: "Linked PHYs", num_phys: "PHYs", path_counts: "Path counts" })}
        ${kvRow("Source", formatSasFabricValue(node.evidence))}
      </div>
      ${node.kind === "controller" && node.raw?.iocfacts ? `
        <div class="sas-fabric-inspector-section">
          <h4>Controller details</h4>
          <div class="kv-grid">
            ${kvRow("Max targets", node.raw.iocfacts.maxtargets)}
            ${kvRow("Max expanders", node.raw.iocfacts.maxsasexpanders)}
            ${kvRow("Max enclosures", node.raw.iocfacts.maxenclosures)}
            ${kvRow("Protocol flags", node.raw.iocfacts.protocolflags)}
          </div>
        </div>
      ` : ""}
    `;
  }

  function renderSasFabricInspector(fabric) {
    if (!sasFabricInspectorTitle || !sasFabricInspectorBody) {
      return;
    }
    if (!fabric) {
      sasFabricInspectorTitle.textContent = "Fabric Inspector";
      sasFabricInspectorBody.innerHTML = state.snapshotMode
        ? "This offline copy does not include the connection map."
        : "Press Topology to load the connection map.";
      return;
    }
    const trace = selectedSasFabricTrace();
    const node = selectedSasFabricNode();
    if (trace) {
      sasFabricInspectorTitle.textContent = `Selected ${formatSasFabricKind(trace.kind)}`;
      sasFabricInspectorBody.innerHTML = renderSasFabricTraceInspector(trace);
      return;
    }
    if (node) {
      sasFabricInspectorTitle.textContent = `Selected ${formatSasFabricKind(node.kind)}`;
      sasFabricInspectorBody.innerHTML = renderSasFabricNodeInspector(node);
      return;
    }
    sasFabricInspectorTitle.textContent = "Fabric Inspector";
    const viewSlotNote = sasFabricViewSlotNote();
    sasFabricInspectorBody.innerHTML = viewSlotNote
      ? `<p class="sas-fabric-view-slot-note">${escapeHtml(viewSlotNote)}</p>`
      : "Pick a controller, cable path, or bay.";
  }

  function renderSasFabric() {
    if (!sasFabricPanel) {
      return;
    }
    sasFabricPanel.classList.toggle("hidden", !state.sasFabric.open);
    const demoPage = state.snapshotMode && document.getElementById("demo-open-fabric");
    if (demoPage) {
      const map = bootstrap.preloadedSasFabric;
      demoPage.classList.toggle("hidden", !map || state.selectedSystemId !== map.system_id
        || state.selectedEnclosureId !== map.selected_enclosure_id || Boolean(state.selectedStorageViewRuntimeId));
    }
    if (sasFabricToggleButton) {
      sasFabricToggleButton.classList.toggle("active", state.sasFabric.open);
      sasFabricToggleButton.setAttribute("aria-expanded", state.sasFabric.open ? "true" : "false");
    }
    if (sasFabricRefreshButton) {
      sasFabricRefreshButton.disabled = state.snapshotMode || state.sasFabric.loading;
    }
    if (sasFabricShowAllButton) {
      const hideShowAll = !selectedSasFabricTrace() && !selectedSasFabricNode();
      // The heading survives map rerenders. Move focus before hiding the
      // activated control, including when a selected bay is cleared.
      if (hideShowAll && state.sasFabric.open && document.activeElement === sasFabricShowAllButton) {
        document.getElementById("sas-fabric-heading")?.focus({ preventScroll: true });
      }
      sasFabricShowAllButton.classList.toggle("hidden", hideShowAll);
    }
    if (!state.sasFabric.open) {
      return;
    }
    const fabric = state.sasFabric.data;
    if (fabric && !sasFabricTraceById(state.sasFabric.selectedTraceId, fabric) && !state.sasFabric.selectedNodeId) {
      state.sasFabric.selectedTraceId = resolveSasFabricTraceId(state.sasFabric.selectedTraceId, fabric);
    }
    if (sasFabricSummary) {
      if (fabric) {
        sasFabricSummary.textContent = sasFabricCountSummary(fabric);
      } else {
        sasFabricSummary.textContent = state.sasFabric.loading
          ? "Loading..."
          : "Shows how disks connect to controllers.";
      }
    }
    if (sasFabricStatus) {
      if (state.snapshotMode) {
        sasFabricStatus.className = "warning-item muted compact";
        sasFabricStatus.textContent = fabric
          ? "This offline copy shows a saved connection map. It cannot refresh."
          : "This offline copy does not include the connection map.";
      } else if (state.sasFabric.error) {
        sasFabricStatus.className = "warning-item compact";
        sasFabricStatus.textContent = `Storage Fabric load failed: ${state.sasFabric.error}`;
      } else if (state.sasFabric.loading) {
        sasFabricStatus.className = "warning-item muted compact";
        sasFabricStatus.textContent = fabric ? "Refreshing..." : "Loading...";
      } else if (fabric?.available === false) {
        sasFabricStatus.className = "warning-item compact";
        sasFabricStatus.textContent = sasFabricList(fabric.warnings)[0] || "Not available on this system.";
      } else if (sasFabricList(fabric?.warnings).length) {
        const fabricWarnings = sasFabricList(fabric.warnings);
        const enrichmentOnly = fabricWarnings.every(isSasFabricEnrichmentWarning);
        sasFabricStatus.className = enrichmentOnly ? "warning-item muted compact" : "warning-item compact";
        sasFabricStatus.textContent = fabricWarnings.join(" ");
      } else if (fabric) {
        sasFabricStatus.className = "warning-item muted compact";
        sasFabricStatus.textContent = `Connection map loaded for ${fabric.selected_enclosure_label || fabric.system_label || "the current selection"}.`;
      } else {
        sasFabricStatus.className = "warning-item muted compact";
        sasFabricStatus.textContent = "Press Topology to load the connection map.";
      }
    }
    if (sasFabricLanes) {
      if (!fabric) {
        sasFabricLanes.innerHTML = state.snapshotMode
          ? '<div class="warning-item muted compact">This offline copy does not include the connection map.</div>'
          : '<div class="warning-item muted compact">Not loaded yet.</div>';
      } else if (fabric.available === false) {
        sasFabricLanes.innerHTML = '<div class="warning-item muted compact">Not available on this system.</div>';
      } else {
        sasFabricLanes.innerHTML = renderSasFabricMap(fabric);
      }
      const fabricLayout = sasFabricLanes.closest?.(".sas-fabric-layout");
      if (fabricLayout) {
        const laneMins = Array.from(sasFabricLanes.querySelectorAll?.(".sas-fabric-bay-layout") || [])
          .map((layout) => parseFloat(layout.style?.getPropertyValue("--sas-lane-min")))
          .filter((value) => Number.isFinite(value) && value > 0);
        if (laneMins.length) {
          fabricLayout.style.setProperty("--sas-lane-min", `${Math.max(...laneMins)}px`);
        } else {
          fabricLayout.style.removeProperty("--sas-lane-min");
        }
      }
    }
    renderSasFabricInspector(fabric);
  }

  async function fetchSasFabric(force = false, quiet = true, checking = false, setStatus = readStatus(checking)) {
    if (state.snapshotMode || state.mappingReadback || !sasFabricPanel) {
      return;
    }
    const scopeKey = sasFabricScopeKey();
    if (!force && !checking && state.sasFabric.data && state.sasFabric.scopeKey === scopeKey) {
      renderSasFabric();
      return;
    }
    if (!force && !checking && state.sasFabric.loading && state.sasFabric.pendingScopeKey === scopeKey) {
      return;
    }
    const requestToken = state.sasFabric.requestToken + 1;
    state.sasFabric.requestToken = requestToken;
    state.sasFabric.loading = true;
    state.sasFabric.pendingScopeKey = scopeKey;
    state.sasFabric.error = null;
    renderSasFabric();
    try {
      const params = buildSelectionParams();
      params.set("force", force ? "true" : "false");
      const readFabric = () => fetchJson(`/api/sas-fabric?${params.toString()}`);
      // Only a non-forced load is retried after "still refreshing" (#1144).
      const payload = force || checking
        ? await readFabric()
        : await retryBusyRead(readFabric, { isCurrent: () => requestToken === state.sasFabric.requestToken });
      if (requestToken !== state.sasFabric.requestToken) {
        return;
      }
      state.sasFabric.data = payload;
      state.sasFabric.scopeKey = scopeKey;
      state.sasFabric.error = null;
      if (state.sasFabric.selectedNodeId && !sasFabricNodeById(state.sasFabric.selectedNodeId, payload)) {
        state.sasFabric.selectedNodeId = null;
      }
      if (!state.sasFabric.selectedNodeId) {
        state.sasFabric.selectedTraceId = resolveSasFabricTraceId(state.sasFabric.selectedTraceId, payload);
      }
      if (!quiet) {
        setStatus("Storage Fabric refreshed.");
      }
    } catch (error) {
      if (requestToken !== state.sasFabric.requestToken) {
        return;
      }
      if (force && error.unknown) {
        setStatus(error.message, "warning");
        return fetchSasFabric(false, true, true);
      }
      state.sasFabric.error = error.message || String(error);
      if (!quiet) {
        setStatus(`Storage Fabric refresh failed: ${state.sasFabric.error}`, "error");
      }
    } finally {
      if (requestToken === state.sasFabric.requestToken) {
        state.sasFabric.loading = false;
        state.sasFabric.pendingScopeKey = null;
        renderAll();
      }
    }
  }

  function isSasFabricEnrichmentWarning(warning) {
    const text = String(warning || "").toLowerCase();
    return text.includes("sas fabric enrichment probes")
      || text.includes("storage fabric enrichment probes")
      || text.includes("fabric map is built from linux ses slot evidence")
      || text.includes("storage fabric is built from")
      || text.includes("storage fabric map is built from");
  }



  function currentUiScopeKey() {
    return JSON.stringify([state.selectedSystemId || null, state.selectedEnclosureId || null]);
  }

  function inventoryScopeMatchesSelection() {
    return Boolean(!state.mappingReadback && state.snapshot
      && state.snapshot.selected_system_id === state.selectedSystemId
      && (!state.selectedEnclosureId || state.snapshot.selected_enclosure_id === state.selectedEnclosureId));
  }

  function captureMutationContext(action) {
    if (!inventoryScopeMatchesSelection() || (state.selectedStorageViewRuntimeId
      && (state.storageViewsRuntimeLoading || state.storageViewsRuntimeError))) {
      setStatus("Inventory for this selection is not loaded. Refresh before making changes.", "error");
      return null;
    }
    const scope = currentUiScopeKey();
    const key = JSON.stringify([scope, action]);
    state.mutationsInFlight ||= {};
    if (state.mutationsInFlight[key]) return null;
    const context = {
      key, scope, systemId: state.selectedSystemId,
      label: [
        state.snapshot?.selected_system_label || state.snapshot?.selected_system_id || state.selectedSystemId,
        state.snapshot?.selected_enclosure_label || state.snapshot?.selected_enclosure_id,
      ].filter(Boolean).join(" / "),
      epoch: state.latestRefreshToken || 0,
      selectionEpoch: state.selectionEpoch || 0,
      slot: state.selectedSlot,
      view: state.selectedStorageViewRuntimeId || "",
      draft: state.mappingDraftRevision || 0,
    };
    state.mutationsInFlight[key] = context;
    return context;
  }

  function mutationContextIsCurrent(context) {
    return Boolean(context && isSelectedBay(context)
      && context.epoch === (state.latestRefreshToken || 0)
      && context.selectionEpoch === (state.selectionEpoch || 0)
      && context.draft === (state.mappingDraftRevision || 0));
  }

  function finishMutationContext(context, succeeded = false) {
    if (!context) return;
    delete state.mutationsInFlight[context.key];
    // A browser scope change does not cancel the appliance write. Keep its
    // outcome without presenting it as the result of the newly selected scope.
    state.mutationResults ||= {};
    state.mutationResults[context.key] = { succeeded };
    for (const [key, snapshot] of Object.entries(state.snapshotReuseCache || {})) {
      if (snapshot.selected_system_id === context.systemId) delete state.snapshotReuseCache[key];
    }
  }

  function renderScopeAvailability() {
    const matched = inventoryScopeMatchesSelection();
    const runtimeUnavailable = Boolean(state.selectedStorageViewRuntimeId
      && (state.storageViewsRuntimeLoading || state.storageViewsRuntimeError));
    const unavailable = !matched || runtimeUnavailable;
    if (unavailable && state.storageViewsOutdated && mappingForm?.contains(document.activeElement)) {
      state.mappingFocus = { element: document.activeElement, scope: state.mappingFormScopeKey };
    }
    for (const element of [grid, detailContent, detailSecondary, mappingForm]) {
      if (element) element.inert = unavailable;
    }
    // A committed write may have returned the pre-write snapshot. Leave the
    // selectors and Refresh available, but not those bays or their counts.
    const waiting = Boolean(state.mappingReadback);
    if (!state.snapshotMode) {
      document.querySelectorAll("main.content-grid, .mapping-health-panel, #inventory-evidence-disclosure")
        .forEach((panel) => panel.classList.toggle("hidden", waiting));
    }
    if (waiting) {
      detailSecondary?.classList.add("hidden");
      detailHistoryPanel?.classList.add("hidden");
      hideSlotTooltip();
    }
    if (!unavailable && state.mappingFocus) {
      const { element, scope } = state.mappingFocus;
      state.mappingFocus = null;
      if (document.activeElement === document.body && state.mappingFormScopeKey === scope) {
        element.focus({ preventScroll: true });
      }
    }
    grid?.setAttribute("aria-busy", String(unavailable));
    const note = document.getElementById("inventory-scope-note");
    if (note) {
      note.classList.toggle("hidden", !unavailable && !state.inventoryCheckMissed);
      note.textContent = waiting && state.mappingReadback.scope !== currentUiScopeKey()
        ? "The bays are hidden until the new enclosure loads. Use Refresh to retry."
        : state.mappingReadback?.warning || (!matched
        ? "Still showing the previous enclosure. Bay actions are off until the new one loads. Use Refresh to retry."
        : "Previous storage view. Slot actions are unavailable until its refresh succeeds.");
      if (!unavailable && state.inventoryCheckMissed) note.textContent = "The bays may be out of date. Use Refresh to check again.";
    }
    if (exportSnapshotButton) exportSnapshotButton.disabled = unavailable || state.export.running;
    if (mappingImportFile) mappingImportFile.disabled = !matched;
    if (!matched) {
      for (const element of [enclosureAliasEditButton, importMappingsButton]) {
        if (element) element.disabled = true;
      }
    }
  }

  function renderStorageViewRuntimeStatus() {
    const note = document.getElementById("storage-view-runtime-note");
    const retry = document.getElementById("storage-view-runtime-retry");
    if (note) {
      note.classList.toggle("hidden", !state.storageViewsRuntimeError && !state.storageViewsRuntimeLoading);
      note.textContent = state.storageViewsRuntimeError
        ? "Storage views unavailable. Previous views are not actionable. Retry the refresh."
        : state.storageViewsRuntimeLoading ? "Refreshing storage views. Previous views are not actionable." : "";
    }
    if (retry) {
      retry.classList.toggle("hidden", !state.storageViewsRuntimeError);
      retry.disabled = state.storageViewsRuntimeLoading;
    }
    renderScopeAvailability();
  }

  function cloneJsonValue(value) {
    return value === undefined ? undefined : JSON.parse(JSON.stringify(value));
  }

  function snapshotReuseCacheKey(systemId, enclosureId = null) {
    return `${systemId || "__system__"}::${enclosureId || "__auto__"}`;
  }

  function snapshotUpdatedMs(snapshot) {
    // Two pictures of one host read have the same read time.
    const parsed = Date.parse(snapshot?.generated_at || snapshot?.last_updated || "");
    return Number.isFinite(parsed) ? parsed : 0;
  }

  function snapshotHasTrustedTopology(snapshot) {
    if (!snapshot) {
      return false;
    }
    const platform = String(snapshot.selected_system_platform || "").toLowerCase();
    if (platform !== "quantastor") {
      return true;
    }
    const platformContext = snapshot.platform_context;
    if (!platformContext || typeof platformContext !== "object") {
      return true;
    }
    return platformContext.topology_complete !== false;
  }

  function rememberReusableSnapshot(snapshot) {
    if (!snapshot || !snapshot.selected_system_id || !snapshotHasTrustedTopology(snapshot)) {
      return;
    }
    const cloned = cloneJsonValue(snapshot);
    state.snapshotReuseCache[snapshotReuseCacheKey(snapshot.selected_system_id, snapshot.selected_enclosure_id || null)] = cloned;
    state.snapshotReuseCache[snapshotReuseCacheKey(snapshot.selected_system_id, null)] = cloned;
  }

  function findReusableSnapshot(systemId, enclosureId = null) {
    const exact = state.snapshotReuseCache[snapshotReuseCacheKey(systemId, enclosureId)];
    if (exact) {
      return cloneJsonValue(exact);
    }
    return null;
  }

  function applyReusableSnapshot(systemId, enclosureId = null) {
    const reusableSnapshot = findReusableSnapshot(systemId, enclosureId);
    if (!reusableSnapshot) {
      return false;
    }
    applySnapshot(reusableSnapshot);
    renderAll();
    return true;
  }

  // A new device name alone is not another disk (#525), nor is an unread bay.
  function bayHoldsAnotherDisk(before, now) {
    if (now && slotOccupancy(now) === "unknown") return false;
    if (smartDiskIdentity(before) || smartDiskIdentity(now)) return !savedSmartIdentityMatchesLive(before, now);
    return slotOccupancy(before) !== slotOccupancy(now) || (before?.device_name || "") !== (now?.device_name || "");
  }

  function applySnapshot(snapshot, mappingChanged = false) {
    const replacingBays = Boolean(state.mappingReadback);
    state.mappingReadback = null;
    state.inventoryCheckMissed = false;
    rememberReusableSnapshot(snapshot);
    const previousSlots = state.snapshot.slots || [];
    const previousSmartKeys = previousSlots.map(getSmartCacheKey).sort().join("\n");
    const previousSmartScope = currentSmartPrefetchScopeKey();
    const nextSystemId = snapshot.selected_system_id || state.selectedSystemId;
    state.snapshot = snapshot;
    syncWritePolicyFromSnapshot(snapshot);
    noteServerAppVersion(snapshot.app_version);
    state.layoutRows = snapshot.layout_rows || state.layoutRows || [];
    state.selectedSystemId = nextSystemId;
    state.selectedEnclosureId = snapshot.selected_enclosure_id || null;
    advanceSnapshotExportSourceGeneration();
    const scopeChanged = previousSmartScope !== currentSmartPrefetchScopeKey();
    if (mappingChanged || scopeChanged
      || previousSmartKeys !== (snapshot.slots || []).map(getSmartCacheKey).sort().join("\n")) {
      invalidateSmartRequests();
    }
    const disksChanged = scopeChanged || previousSlots.length !== (snapshot.slots || []).length
      || previousSlots.some((slot) => bayHoldsAnotherDisk(slot, getSlotById(slot.slot)));
    if (!state.snapshotMode && (mappingChanged || disksChanged || replacingBays)) {
      if (mappingChanged) state.smartSummaries = {};
      state.storageViewsOutdated = true;
      state.storageViewsRuntimeRequestToken += 1;
      state.storageViewsRuntimeError = null;
      state.storageViewsRuntimeLoading = true;
      resetSasFabricData(!disksChanged);
    }
    pruneSmartSummaryCache();
    dropMissingSelection();
  }

  function pruneSmartSummaryCache() {
    const validKeys = new Set(
      (state.snapshot.slots || []).map((slot) => getSmartCacheKey(slot))
    );
    const systemPart = state.snapshot.selected_system_id || state.selectedSystemId || "system";
    const savedPrefix = `${systemPart}|storage-view|`;
    const savedKeys = new Set((state.storageViewsRuntime?.views || []).flatMap((view) => (view.slots || []).map((slot) => getStorageViewSmartCacheKey(view, slot))));
    const currentScopePrefix = `${currentSmartPrefetchScopeKey()}|`;
    Object.keys(state.smartSummaries).forEach((key) => {
      const entry = state.smartSummaries[key];
      const stale = smartSummaryAgeMs(entry) > SMART_SUMMARY_CACHE_TTL_MS && !isSmartEntryInFlight(entry);
      const invalidForCurrentScope = (key.startsWith(currentScopePrefix) && !validKeys.has(key))
        || (key.startsWith(savedPrefix) && !savedKeys.has(key));
      if ((stale && !entry.data?.health_read_at) || invalidForCurrentScope) {
        delete state.smartSummaries[key];
      }
    });
  }

  function replaceLocationIfChanged(nextUrl) {
    const currentUrl = `${window.location.pathname}${window.location.search}`;
    if (currentUrl === nextUrl) {
      return false;
    }
    window.history.replaceState({}, "", nextUrl);
    return true;
  }

  function syncLocation() {
    if (state.snapshotMode) {
      return;
    }
    const params = buildSelectionParams({ includeStorageView: true });
    const query = params.toString();
    replaceLocationIfChanged(query ? `/?${query}` : "/");
  }

  // What a read may say. The status line keeps the result of an action until a person acts again or a
  // read that started later has news. The check after an action says nothing there.
  function readStatus(followsAction = false) {
    const started = state.statusOrder = (state.statusOrder || 0) + 1;
    return (message, tone, ofWrite = false) => {
      const newerResult = followsAction || started <= (state.actionResult || 0);
      if (newerResult && !ofWrite) return false;
      // The warning of a saved assignment waits for its readback. It joins a newer result, neither replaces the other.
      setStatus(newerResult ? `${statusText.textContent} ${message}`.trim() : message, tone, tone === "warning");
      return true;
    };
  }

  function setStatus(message, tone = "info", result = true) {
    if (result) state.actionResult = state.statusOrder = (state.statusOrder || 0) + 1;
    state.refreshErrorShown = false;
    setTextIfChanged(statusText, message);
    statusText.dataset.tone = tone;
  }

  // A small message that is not the result of a change. A warning or an error stays in front of it.
  function setNotice(message) {
    const last = state.statusNotice;
    const warning = last?.line === statusText.textContent ? last.warning
      : ["error", "warning"].includes(statusText.dataset.tone) ? statusText.textContent : "";
    const line = `${warning} ${message}`.trim();
    state.statusNotice = { line, warning };
    setTextIfChanged(statusText, line);
    if (!warning) statusText.dataset.tone = "info";
  }

  function isSelectedBay({ scope, view, slot }) {
    return scope === currentUiScopeKey() && view === (state.selectedStorageViewRuntimeId || "") && slot === state.selectedSlot;
  }

  // The notice below the light buttons. It belongs to one bay and is separate from the status line.
  function showLightNotice(notice = state.lightNotice) {
    state.lightNotice = notice && isSelectedBay(notice) ? notice : null;
    if (!detailLightNotice) return;
    setTextIfChanged(detailLightNotice, state.lightNotice?.text || "");
    detailLightNotice.dataset.tone = state.lightNotice?.tone || "info";
  }

  function noteServerAppVersion(serverVersion) {
    const pageVersion = typeof bootstrap.appVersion === "string" ? bootstrap.appVersion : "";
    if (!pageVersion || typeof serverVersion !== "string" || !serverVersion) {
      return;
    }
    const updated = serverVersion !== pageVersion;
    if (updated === Boolean(state.appUpdated)) {
      return;
    }
    state.appUpdated = updated;
    renderAppVersionNote();
    if (updated) {
      setStatus("The app was updated. Reload this page.", "error");
    }
  }

  // While the first release check runs or has failed (DNS not ready at boot),
  // poll a few times, trailing the server 60 s / 5 min / hourly retries.
  const RELEASE_NOTE_POLL_DELAYS_MS = [20000, 75000, 320000];

  function releaseNoteNeedsRefresh(status) {
    return status === "checking" || status === "error";
  }

  function scheduleReleaseNoteRefresh(attempt = 0) {
    if (state.snapshotMode || !appVersionNote || attempt >= RELEASE_NOTE_POLL_DELAYS_MS.length) {
      return;
    }
    // The server renders the status as a version-note-<status> class.
    const initialStatus = appVersionNote.classList.contains("version-note-checking")
      ? "checking"
      : appVersionNote.classList.contains("version-note-error") ? "error" : "";
    if (attempt === 0 && !releaseNoteNeedsRefresh(initialStatus)) {
      return;
    }
    window.setTimeout(() => {
      void refreshReleaseNote(attempt);
    }, RELEASE_NOTE_POLL_DELAYS_MS[attempt]);
  }

  async function refreshReleaseNote(attempt) {
    let payload;
    try {
      payload = await fetchJson("/api/release-status");
    } catch (_error) {
      scheduleReleaseNoteRefresh(attempt + 1);
      return;
    }
    const status = String(payload?.status || "unknown");
    const summary = String(payload?.summary || "").trim();
    if (!state.appUpdated && status !== "disabled" && summary) {
      applyReleaseNoteLink(payload?.latest_url);
      setTextIfChanged(appVersionNote, summary);
      appVersionNote.className = `meta-note version-note version-note-${status.replace(/[^a-z-]/g, "") || "unknown"}`;
    }
    if (releaseNoteNeedsRefresh(status)) {
      scheduleReleaseNoteRefresh(attempt + 1);
    }
  }

  // The server renders a link only when it already knows the release URL; a
  // note that started as checking/error is a <span>. Swap in an https link.
  function applyReleaseNoteLink(rawUrl) {
    let url;
    try {
      url = new URL(String(rawUrl || ""));
    } catch (_error) {
      return;
    }
    if (url.protocol !== "https:") {
      return;
    }
    if (String(appVersionNote.tagName || "").toUpperCase() !== "A") {
      const link = document.createElement("a");
      link.id = appVersionNote.id;
      link.target = "_blank";
      link.rel = "noopener";
      link.textContent = appVersionNote.textContent;
      link.className = appVersionNote.className;
      appVersionNote.replaceWith(link);
      appVersionNote = link;
    }
    appVersionNote.href = url.href;
  }

  function renderAppVersionNote() {
    if (!appVersionNote || !state.appUpdated) {
      return;
    }
    setTextIfChanged(appVersionNote, "The app was updated. Reload this page.");
    appVersionNote.className = "meta-note version-note version-note-update-available";
  }

  // Effective write policy for the main UI. Offline snapshots have no
  // policy. Basic-mode credentials exist only in this page's state.
  function normalizeWritePolicy(raw) {
    if (!raw || typeof raw !== "object") {
      return { enabled: true, mode: "", reason: "", publicOrigin: "" };
    }
    const publicOrigin = typeof raw.publicOrigin === "string"
      ? raw.publicOrigin
      : (typeof raw.public_origin === "string" ? raw.public_origin : "");
    return {
      enabled: raw.enabled !== false,
      mode: typeof raw.mode === "string" ? raw.mode : "",
      reason: typeof raw.reason === "string" ? raw.reason : "",
      publicOrigin,
    };
  }

  // Each refresh carries the server policy, so a page told "no" follows the
  // server again; a signed-in Basic-mode page keeps its own enabled state.
  function syncWritePolicyFromSnapshot(snapshot) {
    const raw = snapshot?.write_policy;
    if (!raw || typeof raw !== "object") {
      return false;
    }
    const policy = normalizeWritePolicy(raw);
    if (policy.mode === "basic" && state.writeAuthorization) {
      policy.enabled = true;
      policy.reason = "";
    }
    applyWritePolicy(policy);
    return true;
  }

  function describeWriteRejection(error) {
    // Both the "Main UI" wording and the older "Read UI" wording, so a stale
    // tab or an older server still gets the plain sentence.
    const originRefusals = [
      "Cross-origin Main UI mutation rejected.",
      "Main UI authorization mode is unavailable.",
      "Cross-origin Read UI mutation rejected.",
      "Read UI authorization mode is unavailable.",
    ];
    const detail = typeof error?.detail === "string" ? error.detail : "";
    if (!originRefusals.includes(detail)) {
      return detail || error?.message || `Request failed with ${Number(error?.status) || 403}`;
    }
    const origin = state.writePolicy?.publicOrigin || "";
    return origin
      ? `This server does not allow changes from this address. Open the UI at ${origin}.`
      : "This server does not allow changes from this address.";
  }

  function writePolicyAllowsWrites() {
    return state.writePolicy?.enabled !== false;
  }

  function writePolicyReason() {
    return state.writePolicy?.reason || "Changes are turned off on this server.";
  }

  function writePolicyControls() {
    const controls = [
      ...ledButtons,
      ...(typeof diskInventorySyncButtons !== "undefined" && Array.isArray(diskInventorySyncButtons)
        ? diskInventorySyncButtons
        : []),
      clearMappingButton,
      importMappingsButton,
      enclosureAliasEditButton,
      enclosureAliasClear,
    ];
    if (mappingForm && typeof mappingForm.querySelector === "function") {
      controls.push(mappingForm.querySelector('button[type="submit"]'));
    }
    if (enclosureAliasForm && typeof enclosureAliasForm.querySelector === "function") {
      controls.push(enclosureAliasForm.querySelector('button[type="submit"]'));
    }
    return controls.filter(Boolean);
  }

  function syncWritePolicyControls() {
    const reason = writePolicyReason();
    writePolicyControls().forEach((control) => {
      if (writePolicyAllowsWrites()) {
        if (control.dataset?.writePolicyDisabled === "true") {
          control.disabled = false;
          control.title = control.dataset.writePolicyPreviousTitle || "";
          if (control.dataset.writePolicyHadDescribedBy === "true") {
            control.setAttribute(
              "aria-describedby",
              control.dataset.writePolicyPreviousDescribedBy || "",
            );
          } else {
            control.removeAttribute?.("aria-describedby");
          }
          delete control.dataset.writePolicyDisabled;
          delete control.dataset.writePolicyReason;
          delete control.dataset.writePolicyPreviousTitle;
          delete control.dataset.writePolicyHadDescribedBy;
          delete control.dataset.writePolicyPreviousDescribedBy;
        }
        return;
      }
      if (control.dataset?.writePolicyDisabled !== "true") {
        if (control.disabled) {
          return;
        }
        control.dataset.writePolicyDisabled = "true";
        control.dataset.writePolicyPreviousTitle = control.title || "";
        const previousDescribedBy = control.getAttribute?.("aria-describedby");
        control.dataset.writePolicyHadDescribedBy = previousDescribedBy === null ? "false" : "true";
        control.dataset.writePolicyPreviousDescribedBy = previousDescribedBy || "";
      }
      control.disabled = true;
      control.title = reason;
      control.dataset.writePolicyReason = reason;
      control.setAttribute("aria-describedby", "write-policy-notice");
    });
  }

  function encodeBasicAuthorization(username, password) {
    const bytes = new TextEncoder().encode(`${username}:${password}`);
    let binary = "";
    bytes.forEach((byte) => {
      binary += String.fromCharCode(byte);
    });
    return `Basic ${btoa(binary)}`;
  }

  function readUiAuthenticatedHeaders(url, headers = {}) {
    if (state.writePolicy?.mode === "network") {
      return headers;
    }
    if (!state.writeAuthorization) {
      const failure = new Error("Sign in to make changes.");
      failure.status = 401;
      throw failure;
    }
    const target = new URL(url, window.location.href);
    if (target.origin !== window.location.origin) {
      const failure = new Error("Write credentials can only be sent to a same-origin endpoint.");
      failure.status = 403;
      throw failure;
    }
    return { ...headers, Authorization: state.writeAuthorization };
  }

  function clearReadUiAuthorization() {
    state.writeAuthRequestToken = (state.writeAuthRequestToken || 0) + 1;
    state.writeAuthPending = false;
    state.writeAuthorization = null;
    if (readUiAuthUsername) {
      readUiAuthUsername.value = "";
    }
    if (readUiAuthPassword) {
      readUiAuthPassword.value = "";
    }
  }

  function renderReadUiAuth() {
    if (!readUiAuthPanel) {
      return;
    }
    const available = !state.snapshotMode && state.writePolicy?.mode === "basic";
    readUiAuthPanel.classList.toggle("hidden", !available);
    if (!available) {
      return;
    }
    const signedIn = Boolean(state.writeAuthorization);
    readUiAuthForm?.classList.toggle("hidden", signedIn);
    readUiAuthSignOut?.classList.toggle("hidden", !signedIn);
    if (readUiAuthUsername) readUiAuthUsername.disabled = state.writeAuthPending;
    if (readUiAuthPassword) readUiAuthPassword.disabled = state.writeAuthPending;
    if (readUiAuthSubmit) readUiAuthSubmit.disabled = state.writeAuthPending;
    if (readUiAuthStatus) {
      let authStatusText;
      if (state.writeAuthPending) {
        authStatusText = "Checking credentials...";
      } else if (signedIn && writePolicyAllowsWrites()) {
        authStatusText = "Signed in. You will be signed out when you reload this page.";
      } else if (signedIn) {
        authStatusText = `Signed in, but changes are blocked. ${writePolicyReason()}`;
      } else {
        authStatusText = "You can look around without signing in.";
      }
      if (readUiAuthStatus.textContent !== authStatusText) {
        readUiAuthStatus.textContent = authStatusText;
      }
    }
  }

  function renderWritePolicyNotice() {
    if (!writePolicyNotice) {
      return;
    }
    if (writePolicyAllowsWrites()) {
      writePolicyNotice.textContent = "";
      writePolicyNotice.classList.add("hidden");
      return;
    }
    writePolicyNotice.textContent = writePolicyReason();
    writePolicyNotice.classList.remove("hidden");
  }

  // The public origin comes from the bootstrap and inventory refreshes; auth
  // policies omit it, so keep the last known one for wrong-origin guidance.
  function applyWritePolicy(policy) {
    const retainedOrigin = state.writePolicy?.publicOrigin || "";
    const nextPolicy = normalizeWritePolicy(policy);
    if (!nextPolicy.publicOrigin) {
      nextPolicy.publicOrigin = retainedOrigin;
    }
    state.writePolicy = nextPolicy;
    document.body?.classList?.toggle("read-only-display", nextPolicy.mode === "read_only");
    renderWritePolicyNotice();
    syncWritePolicyControls();
    if (typeof renderDiskInventorySyncControls === "function") {
      renderDiskInventorySyncControls();
    }
    renderReadUiAuth();
  }

  function writeBlockedByPolicy() {
    if (writePolicyAllowsWrites()) {
      return false;
    }
    setStatus(writePolicyReason(), "error");
    return true;
  }

  const UPGRADE_NOTICE_STORAGE_KEY = "truenas-jbod-ui.upgrade-notice-dismissed";

  function upgradeNoticeVersion() {
    return upgradeNotice?.dataset?.noticeVersion || "";
  }

  function upgradeNoticeDismissedLocally() {
    const stored = loadStoredJson(UPGRADE_NOTICE_STORAGE_KEY);
    return Boolean(stored && stored.version && stored.version === upgradeNoticeVersion());
  }

  function renderUpgradeNotice() {
    if (!upgradeNotice) {
      return;
    }
    upgradeNotice.classList.toggle("hidden", state.snapshotMode);
    if (upgradeNoticeDismissedLocally() || upgradeNotice.dataset.dismissedLocally === "true") {
      // A server-rendered pending notice is not proof of install-wide dismissal.
      if (upgradeNoticeText) {
        upgradeNoticeText.textContent = "Notice acknowledged in this browser, but dismissal is not saved for this install. Sign in if required, then retry.";
      }
      if (upgradeNoticeDismiss) upgradeNoticeDismiss.textContent = "Retry saving dismissal";
    }
  }

  async function dismissUpgradeNotice() {
    if (!upgradeNotice || upgradeNoticeDismiss?.disabled || state.snapshotMode) {
      return;
    }
    // Only this notice changes. Do not reload, reset drafts, or retry automatically.
    storeJson(UPGRADE_NOTICE_STORAGE_KEY, { version: upgradeNoticeVersion() });
    upgradeNotice.dataset.dismissedLocally = "true";
    if (upgradeNoticeDismiss) {
      upgradeNoticeDismiss.disabled = true;
    }
    try {
      await fetchJson("/api/upgrade-notice/dismiss", {
        method: "POST",
        body: JSON.stringify({ version: upgradeNoticeVersion() }),
        readUiAuth: true,
      });
      upgradeNotice.classList.add("hidden");
    } catch (error) {
      if (upgradeNoticeDismiss) upgradeNoticeDismiss.disabled = false;
      if (error.unknown && upgradeNoticeText) upgradeNoticeText.textContent = error.message;
      else renderUpgradeNotice();
    }
  }

  function handleWriteRejection(error) {
    const status = Number(error?.status);
    if (status !== 401 && status !== 403) {
      return false;
    }
    if (status === 401) {
      clearReadUiAuthorization();
      applyWritePolicy({
        enabled: false,
        mode: state.writePolicy?.mode || "",
        publicOrigin: state.writePolicy?.publicOrigin || "",
        reason: typeof error?.detail === "string" && error.detail
          ? error.detail
          : error?.message || `Request failed with ${status}`,
      });
      return true;
    }
    // A 403 refuses one request. The controls stay usable; the message says
    // what to do, and the next refresh re-syncs the policy from the server.
    error.message = describeWriteRejection(error);
    return true;
  }

  async function submitReadUiSignIn(event) {
    event?.preventDefault();
    if (state.snapshotMode || state.writePolicy?.mode !== "basic" || state.writeAuthPending) {
      return;
    }
    const username = readUiAuthUsername?.value || "";
    const password = readUiAuthPassword?.value || "";
    if (!username || !password) {
      setStatus("Enter both the write username and password.", "error");
      return;
    }
    state.writeAuthorization = encodeBasicAuthorization(username, password);
    if (readUiAuthPassword) readUiAuthPassword.value = "";
    state.writeAuthPending = true;
    const requestToken = (state.writeAuthRequestToken || 0) + 1;
    state.writeAuthRequestToken = requestToken;
    renderReadUiAuth();
    try {
      await fetchJson("/api/read-ui/auth/verify", { readUiAuth: true });
      if (requestToken !== state.writeAuthRequestToken) {
        return;
      }
      applyWritePolicy({ enabled: true, mode: "basic", reason: "" });
      renderAll();
      setStatus("Signed in. Write controls are available on this page.");
    } catch (error) {
      if (requestToken !== state.writeAuthRequestToken) {
        return;
      }
      clearReadUiAuthorization();
      applyWritePolicy({
        enabled: false,
        mode: "basic",
        reason: error?.message || "Write sign-in failed.",
      });
      setStatus(error?.message || "Write sign-in failed.", "error");
    } finally {
      if (requestToken === state.writeAuthRequestToken) {
        state.writeAuthPending = false;
      }
      renderReadUiAuth();
    }
  }

  function signOutReadUi() {
    clearReadUiAuthorization();
    applyWritePolicy({
      enabled: false,
      mode: "basic",
      reason: "Sign in to make changes.",
    });
    setStatus("Signed out. You can still look around.");
  }

  function uiPerfNow() {
    return window.performance && typeof window.performance.now === "function"
      ? window.performance.now()
      : Date.now();
  }

  function uiPerfRound(value) {
    return Number.isFinite(value) ? Math.round(value * 10) / 10 : null;
  }

  function uiPerfElapsed(startedAt, finishedAt) {
    return Number.isFinite(startedAt) && Number.isFinite(finishedAt)
      ? uiPerfRound(finishedAt - startedAt)
      : null;
  }

  function uiPerfReasonLabel(reason) {
    switch (reason) {
      case "system-switch":
        return "System Switch";
      case "enclosure-switch":
        return "Enclosure Switch";
      case "startup-led-verify":
        return "Startup LED Verify";
      case "system-switch-led-verify":
        return "System LED Verify";
      case "enclosure-switch-led-verify":
        return "Enclosure LED Verify";
      case "manual-refresh":
        return "Manual Refresh";
      case "auto-refresh":
        return "Auto Refresh";
      default:
        return reason || "UI Timing";
    }
  }

  function refreshStatusMessage(force, reason) {
    if (reason === "mapping-readback") return state.mappingReadback.warning;
    if (reason === "system-switch" || reason === "enclosure-switch") {
      return "Loading...";
    }
    if (reason === "startup-led-verify" || reason === "system-switch-led-verify" || reason === "enclosure-switch-led-verify") {
      return "Checking locate lights...";
    }
    return force ? "Refreshing..." : "Auto refreshing...";
  }

  function shouldQueueIdentifyVerify() {
    if (state.snapshotMode || !state.snapshot || state.writePolicy?.mode === "read_only") {
      return false;
    }
    if (currentPlatform() !== "quantastor") {
      return false;
    }
    return Array.isArray(state.snapshot.slots) && state.snapshot.slots.some((slot) => (
      slot && (slot.led_supported || slot.identify_active || slot.led_backend === "quantastor_sg_ses")
    ));
  }

  function queueIdentifyVerify(reason) {
    if (!shouldQueueIdentifyVerify()) {
      return;
    }
    if (state.identifyVerifyTimerId) {
      window.clearTimeout(state.identifyVerifyTimerId);
    }
    state.identifyVerifyTimerId = window.setTimeout(() => {
      state.identifyVerifyTimerId = null;
      if (!shouldQueueIdentifyVerify() || state.refreshesInFlight > 0) {
        return;
      }
      void refreshSnapshot(true, `${reason}-led-verify`);
    }, 0);
  }

  function uiPerfScopeLabel(summary) {
    const systemPart = summary.systemId || "system";
    const enclosurePart = summary.enclosureId || "auto";
    return `${systemPart} / ${enclosurePart}`;
  }

  function uiPerfMetricDisplay(summary, key, fallback = "n/a") {
    const value = summary[key];
    if (Number.isFinite(value)) {
      return `${value} ms`;
    }
    if (summary.status === "running") {
      if (key === "historyReadyMs" && !summary.historyTracked) {
        return fallback;
      }
      if (key === "smartReadyMs" && !summary.smartTracked) {
        return fallback;
      }
      return "pending";
    }
    return fallback;
  }

  function buildUiPerfSummary(run, status = null) {
    return {
      id: run.id,
      status: status || run.status || "running",
      reason: run.reason,
      reasonLabel: uiPerfReasonLabel(run.reason),
      systemId: run.systemId || state.selectedSystemId || null,
      enclosureId: run.enclosureId || state.selectedEnclosureId || null,
      startedAtIso: run.startedAtIso,
      requestMs: uiPerfElapsed(run.startedAt, run.inventoryResponseAt),
      paintMs: uiPerfElapsed(run.startedAt, run.renderPaintAt),
      historyReadyMs: uiPerfElapsed(run.startedAt, run.historyReadyAt),
      smartReadyMs: uiPerfElapsed(run.startedAt, run.smartSettledAt),
      settledMs: uiPerfElapsed(run.startedAt, run.settledAt),
      historyTracked: Boolean(run.historyTracked),
      smartTracked: Boolean(run.smartTracked),
      error: run.error || null,
    };
  }

  function syncUiPerfGlobal() {
    window.__JBOD_UI_PERF = {
      enabled: Boolean(state.uiPerf.enabled),
      current: state.uiPerf.currentRun ? buildUiPerfSummary(state.uiPerf.currentRun) : null,
      recentRuns: [...state.uiPerf.recentRuns],
    };
  }

  function renderUiPerfCard(summary, current = false) {
    return `
      <div class="ui-perf-card${current ? " current" : ""}">
        <div class="ui-perf-title">
          <span class="ui-perf-label">${escapeHtml(summary.reasonLabel)}</span>
          <span class="ui-perf-note">${escapeHtml(uiPerfScopeLabel(summary))}</span>
        </div>
        <div class="ui-perf-metrics">
          <div class="ui-perf-metric">
            <span class="ui-perf-metric-label">Request</span>
            <span class="ui-perf-metric-value">${escapeHtml(uiPerfMetricDisplay(summary, "requestMs"))}</span>
          </div>
          <div class="ui-perf-metric">
            <span class="ui-perf-metric-label">Paint</span>
            <span class="ui-perf-metric-value">${escapeHtml(uiPerfMetricDisplay(summary, "paintMs"))}</span>
          </div>
          <div class="ui-perf-metric">
            <span class="ui-perf-metric-label">History</span>
            <span class="ui-perf-metric-value">${escapeHtml(uiPerfMetricDisplay(summary, "historyReadyMs"))}</span>
          </div>
          <div class="ui-perf-metric">
            <span class="ui-perf-metric-label">SMART</span>
            <span class="ui-perf-metric-value">${escapeHtml(uiPerfMetricDisplay(summary, "smartReadyMs"))}</span>
          </div>
          <div class="ui-perf-metric">
            <span class="ui-perf-metric-label">Settled</span>
            <span class="ui-perf-metric-value">${escapeHtml(uiPerfMetricDisplay(summary, "settledMs"))}</span>
          </div>
          <div class="ui-perf-metric">
            <span class="ui-perf-metric-label">Status</span>
            <span class="ui-perf-metric-value">${escapeHtml(summary.error ? `error: ${summary.error}` : summary.status)}</span>
          </div>
        </div>
      </div>
    `;
  }

  function renderUiPerfPanel() {
    if (!uiPerfPanel || !uiPerfSummary || !uiPerfRecent) {
      return;
    }
    if (!state.uiPerf.enabled) {
      uiPerfPanel.classList.add("hidden");
      syncUiPerfGlobal();
      return;
    }

    uiPerfPanel.classList.remove("hidden");
    const currentSummary = state.uiPerf.currentRun ? buildUiPerfSummary(state.uiPerf.currentRun) : null;
    const latestSummary = currentSummary || state.uiPerf.recentRuns[0] || null;
    if (!latestSummary) {
      setTextIfChanged(uiPerfSummary, "Browser timing is idle.");
      uiPerfRecent.innerHTML = "";
      syncUiPerfGlobal();
      return;
    }

    setTextIfChanged(uiPerfSummary, currentSummary
      ? `Current ${currentSummary.reasonLabel.toLowerCase()} on ${uiPerfScopeLabel(currentSummary)}: request ${uiPerfMetricDisplay(currentSummary, "requestMs")}, paint ${uiPerfMetricDisplay(currentSummary, "paintMs")}, history ${uiPerfMetricDisplay(currentSummary, "historyReadyMs")}, SMART ${uiPerfMetricDisplay(currentSummary, "smartReadyMs")}, settled ${uiPerfMetricDisplay(currentSummary, "settledMs")}.`
      : `Last ${latestSummary.reasonLabel.toLowerCase()} on ${uiPerfScopeLabel(latestSummary)}: request ${uiPerfMetricDisplay(latestSummary, "requestMs")}, paint ${uiPerfMetricDisplay(latestSummary, "paintMs")}, history ${uiPerfMetricDisplay(latestSummary, "historyReadyMs")}, SMART ${uiPerfMetricDisplay(latestSummary, "smartReadyMs")}, settled ${uiPerfMetricDisplay(latestSummary, "settledMs")}.`);

    const recentCards = [];
    if (currentSummary) {
      recentCards.push(renderUiPerfCard(currentSummary, true));
    }
    recentCards.push(
      ...state.uiPerf.recentRuns
        .slice(0, UI_PERF_HISTORY_LIMIT)
        .map((summary) => renderUiPerfCard(summary))
    );
    uiPerfRecent.innerHTML = recentCards.join("");
    syncUiPerfGlobal();
  }

  function archiveUiPerfRun(run, status = "done", error = null) {
    if (!run) {
      return;
    }
    run.status = status;
    if (error) {
      run.error = error;
    }
    if (!Number.isFinite(run.settledAt)) {
      run.settledAt = Math.max(
        run.renderPaintAt || 0,
        run.historyReadyAt || 0,
        run.smartSettledAt || 0,
        uiPerfNow()
      );
    }
    const summary = buildUiPerfSummary(run, status);
    state.uiPerf.recentRuns.unshift(summary);
    state.uiPerf.recentRuns = state.uiPerf.recentRuns.slice(0, UI_PERF_HISTORY_LIMIT);
    if (state.uiPerf.currentRun && state.uiPerf.currentRun.id === run.id) {
      state.uiPerf.currentRun = null;
    }
    renderUiPerfPanel();
    console.info("[ui-perf]", summary);
  }

  function maybeFinalizeUiPerfRun(run) {
    if (!run || !state.uiPerf.currentRun || state.uiPerf.currentRun.id !== run.id) {
      return;
    }
    if (!Number.isFinite(run.renderPaintAt)) {
      return;
    }
    if (run.historyTracked && !Number.isFinite(run.historyReadyAt)) {
      return;
    }
    if (run.smartTracked && !Number.isFinite(run.smartSettledAt)) {
      return;
    }
    run.settledAt = Math.max(
      run.renderPaintAt || 0,
      run.historyReadyAt || 0,
      run.smartSettledAt || 0
    );
    archiveUiPerfRun(run, run.error ? "error" : "done");
  }

  function beginUiPerfRun(reason, details = {}) {
    if (!state.uiPerf.enabled) {
      return null;
    }
    if (state.uiPerf.currentRun) {
      archiveUiPerfRun(state.uiPerf.currentRun, "superseded");
    }
    state.uiPerf.currentRun = {
      id: `ui-perf-${++state.uiPerf.runCounter}`,
      reason,
      startedAt: uiPerfNow(),
      startedAtIso: new Date().toISOString(),
      systemId: details.systemId || null,
      enclosureId: details.enclosureId || null,
      inventoryResponseAt: null,
      renderPaintAt: null,
      historyReadyAt: null,
      smartSettledAt: null,
      settledAt: null,
      historyTracked: false,
      smartTracked: false,
      smartScopeKey: null,
      status: "running",
      error: null,
    };
    renderUiPerfPanel();
    return state.uiPerf.currentRun;
  }

  function completeUiPerfHistory(run) {
    if (!run || !state.uiPerf.currentRun || state.uiPerf.currentRun.id !== run.id) {
      return;
    }
    run.historyReadyAt = uiPerfNow();
    renderUiPerfPanel();
    maybeFinalizeUiPerfRun(run);
  }

  function setUiPerfSmartPending(run, tracked, scopeKey) {
    if (!run || !state.uiPerf.currentRun || state.uiPerf.currentRun.id !== run.id) {
      return;
    }
    run.smartTracked = tracked;
    run.smartScopeKey = tracked ? scopeKey : null;
    if (!tracked) {
      run.smartSettledAt = uiPerfNow();
      maybeFinalizeUiPerfRun(run);
    }
    renderUiPerfPanel();
  }

  function completeUiPerfSmart(scopeKey) {
    const run = state.uiPerf.currentRun;
    if (!run || !run.smartTracked || run.smartScopeKey !== scopeKey || Number.isFinite(run.smartSettledAt)) {
      return;
    }
    run.smartSettledAt = uiPerfNow();
    renderUiPerfPanel();
    maybeFinalizeUiPerfRun(run);
  }

  function waitForNextPaint() {
    return new Promise((resolve) => {
      window.requestAnimationFrame(() => window.requestAnimationFrame(resolve));
    });
  }

  function getBrowserTimeZone() {
    try {
      return Intl.DateTimeFormat().resolvedOptions().timeZone || null;
    } catch (error) {
      return null;
    }
  }

  function renderTimezoneLabel() {
    if (!timezoneLabel) {
      return;
    }
    const timeZone = getBrowserTimeZone();
    timezoneLabel.textContent = timeZone ? `Your local time (${timeZone})` : "Your local time";
  }

  function formatTimestamp(value) {
    if (!value) {
      return "n/a";
    }
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) {
      return String(value);
    }
    return date.toLocaleString();
  }

  function renderSnapshotBanner() {
    if (!snapshotGeneratedValue || !state.snapshotMode) {
      return;
    }
    const generatedAt = state.snapshotExportMeta?.generated_at || state.snapshot?.last_updated || null;
    const generatedLabel = generatedAt ? formatTimestamp(generatedAt) : "Unknown";
    snapshotGeneratedValue.textContent = generatedLabel;
    snapshotGeneratedValue.title = generatedAt || "";
    if (snapshotBannerCaptured) {
      const readAt = state.snapshot?.last_updated;
      snapshotBannerCaptured.textContent = readAt
        ? `bays read ${formatTimestamp(readAt)}` : `bays not read, captured ${generatedLabel}`;
      snapshotBannerCaptured.title = readAt || generatedAt || "";
    }
    if (snapshotGeneratedNote) {
      const browserTimeZone = getBrowserTimeZone();
      snapshotGeneratedNote.textContent = browserTimeZone
        ? `Times shown in your local time zone (${browserTimeZone})`
        : "Times shown in your local time zone";
    }
  }

  function stateLabel(slot) {
    return (slot.state || "unknown").replace("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
  }

  function slotLocationLabel(slot) {
    if (slot?.physical_location_known === false) {
      return slot.slot_label || "System disk";
    }
    return `Slot ${slot.slot_label}`;
  }

  function isPlaceholderHintLabel(value) {
    return typeof value === "string" && /^\d+:\d+:\d+:\d+$/.test(value.trim());
  }

  function slotPrimaryLabel(slot) {
    if (slot.device_name && !isPlaceholderHintLabel(slot.device_name)) return slot.device_name;
    if (slot.state === "empty") return "EMPTY";
    if (slot.state === "unknown") return "UNKNOWN";
    if (slot.state === "unmapped") return "UNMAPPED";
    if (slot.state === "identify") return "LOCATE";
    if (slot.state === "fault") return "FAULT";
    if (slotOccupancy(slot) === "present") return "PRESENT";
    return "UNKNOWN";
  }

  // One Linux or ESXi array mounts at the same path on every bay, which cannot
  // tell bays apart (#1066); TrueNAS and QuantaStor pools keep their line.
  function sharedMountPoolName(slots, platform) {
    const key = String(platform || "").toLowerCase();
    if (key !== "linux" && key !== "esxi") return null;
    const disks = (Array.isArray(slots) ? slots : []).filter((slot) => slot && (slot.device_name || slot.serial));
    if (disks.length < 2) return null;
    const first = disks[0].pool_name;
    return first && disks.every((slot) => slot.pool_name === first) ? first : null;
  }

  function liveSlotSecondaryLabel(slot, sharedMount = null) {
    if (sharedMount && slot.pool_name === sharedMount) {
      const serial = String(slot.serial || "").trim();
      if (serial) return serial.length > 8 ? `S/N …${serial.slice(-6)}` : `S/N ${serial}`;
      if (slot.model) return slot.model;
    }
    return slot.pool_name || stateLabel(slot);
  }

  function buildLiveSlotTileMarkup(slot, sharedMount = null) {
    return `
      <span class="slot-status-led" aria-hidden="true"></span>
      <span class="slot-number">${escapeHtml(slot.slot_label)}</span>
      <span class="slot-device"><bdi>${escapeHtml(slotPrimaryLabel(slot))}</bdi></span>
      <span class="slot-pool">${escapeHtml(liveSlotSecondaryLabel(slot, sharedMount))}</span>
      <span class="slot-latch" aria-hidden="true"></span>
    `;
  }

  function isLiveStyledStorageView(view) {
    return Boolean(view && view.kind === "ses_enclosure");
  }

  // A bay number only names a disk inside its own enclosure. A view slot whose
  // candidate was recorded in another enclosure must not borrow this bay.
  function storageViewSlotBayInEnclosure(slot, enclosureId) {
    const slotEnclosureId = slot?.snapshot_enclosure_id ?? null;
    return Boolean(slotEnclosureId) && Boolean(enclosureId) && slotEnclosureId === enclosureId;
  }

  // A chassis view with an unvalidated bay order (#1068) names disks only from
  // saved manual mappings; it never borrows the live bay at the same index.
  function storageViewSlotIsManualOnly(slot) {
    return slot?.manual_mapping_only === true;
  }

  function getLiveBackedStorageViewSlot(view, slot) {
    if (
      !isLiveStyledStorageView(view)
      || !slot
      || storageViewSlotIsManualOnly(slot)
      || !Number.isInteger(slot.snapshot_slot)
    ) {
      return null;
    }
    // getSlotById reads the rendered snapshot, so the bay must belong to it.
    if (!storageViewSlotBayInEnclosure(slot, state.snapshot?.selected_enclosure_id)) {
      return null;
    }
    return getSlotById(slot.snapshot_slot);
  }

  function reportStorageViewActionMismatch() {
    if (!state.selectedStorageViewRuntimeId) {
      return false;
    }
    setStatus(
      "Live actions are unavailable because this saved chassis is backed by a different enclosure than the page snapshot.",
      "error",
    );
    return true;
  }

  function persistentIdLabel(slot) {
    return (
      slot?.persistent_id_label ||
      (usesGenericPersistentIdLabel() ? "Persistent ID" : "GPTID")
    );
  }

  function ledStatusLabel(slot) {
    if (!slot.led_supported && !slot.identify_active) return "Unavailable";
    return slot.identify_active ? "On" : "Off";
  }

  // Plain-language source of a locate-light change, kept in the status line so
  // an experimental UniFi path never looks like a validated one.
  function locateLightSourceLabel(slot) {
    if (!slot || !slot.led_backend) return "an unknown path";
    if (slot.led_backend === "api") return "the TrueNAS API";
    if (slot.led_backend === "unifi_fault") {
      return slot?.raw_status?.experimental_led ? "UniFi over SSH (experimental)" : "UniFi over SSH";
    }
    return "the enclosure over SSH";
  }

  function smartDiskIdentity(slot) {
    if (!slot || slot.identity_state === "unknown" || slot.present === false || slot.occupied === false) return null;
    // Device aliases and bay SAS addresses can be reused by another disk.
    const identity = [slot.serial, slot.logical_unit_id, slot.gptid].map((value) => String(value || "").trim());
    return globalThis.AppSmartFormatters?.smartDiskId?.(slot) || (identity.some(Boolean) ? JSON.stringify(identity) : null);
  }

  function invalidateSmartRequests() {
    if (state.smartReadController) {
      state.smartReadController.abort();
      state.smartReadController = new AbortController();
    }
    state.smartPrefetchToken += 1;
    state.smartSummaryGeneration += 1;
    if (state.smartPrefetchTimerId) window.clearTimeout(state.smartPrefetchTimerId);
    state.smartPrefetchTimerId = null;
    state.smartPrefetchRunning = false;
    state.smartPrefetchScopeKey = null;
    Object.keys(state.smartSummaries).forEach((key) => {
      const entry = state.smartSummaries[key];
      if (entry.refreshing && entry.data?.health_read_at) state.smartSummaries[key] = { ...entry, refreshing: false, requestedAt: 0 };
      else if (entry.loading || entry.refreshing || entry.queued) delete state.smartSummaries[key];
    });
  }

  function smartSnapshotMatchesSelection() {
    if (state.mappingReadback) return false;
    return (!state.selectedSystemId || state.selectedSystemId === state.snapshot.selected_system_id)
      && (!state.selectedEnclosureId || state.selectedEnclosureId === state.snapshot.selected_enclosure_id);
  }

  function getSmartCacheKey(slot) {
    if (!smartSnapshotMatchesSelection()) return null;
    const systemPart = state.snapshot.selected_system_id || state.selectedSystemId || "system";
    const enclosurePart = state.snapshot.selected_enclosure_id || state.selectedEnclosureId || "all-enclosures";
    const identity = smartDiskIdentity(slot);
    return identity ? `${systemPart}|${enclosurePart}|${slot.enclosure_id || enclosurePart}|${slot.slot}|${identity}` : null;
  }

  function getHistoryCacheKey(slot, options = {}) {
    const systemPart = state.snapshot.selected_system_id || state.selectedSystemId || "system";
    const enclosurePart =
      slot?.enclosure_id ||
      state.snapshot.selected_enclosure_id ||
      state.selectedEnclosureId ||
      "all-enclosures";
    if (options.includeWindow === false) {
      return `${systemPart}|${enclosurePart}|${slot.slot}`;
    }
    const identityPart = JSON.stringify([
      slot?.serial, slot?.logical_unit_id, slot?.multipath?.lunid, slot?.persistent_id_label,
      slot?.gptid, slot?.sas_address, slot?.device_name,
    ]);
    const kindPart = options.kind || "bundle";
    const windowPart = currentHistoryWindowHours() === null ? "all" : String(currentHistoryWindowHours());
    const generationPart = state.snapshotMode ? "snapshot" : `generation-${state.history.generation || 0}`;
    return `${systemPart}|${enclosurePart}|${slot.slot}|${identityPart}|${kindPart}|${windowPart}|${generationPart}`;
  }

  function getLiveHistoryCacheEntry(cacheKey, now = Date.now()) {
    if (state.snapshotMode || !cacheKey) {
      return null;
    }
    const entry = state.history.slotCache[cacheKey];
    if (!entry || entry.generation !== state.history.generation || !entry.payload) {
      return null;
    }
    entry.lastAccessedAt = now;
    return {
      ...entry,
      freshness: !entry.requiresRevalidation && now - entry.fetchedAt <= HISTORY_PAYLOAD_CACHE_TTL_MS
        ? "fresh"
        : "stale",
    };
  }

  function storeLiveHistoryPayload(cacheKey, payload, now = Date.now()) {
    if (state.snapshotMode || !cacheKey) {
      return;
    }
    state.history.slotCache[cacheKey] = {
      payload,
      fetchedAt: now,
      lastAccessedAt: now,
      generation: state.history.generation,
      requiresRevalidation: false,
    };
    const cacheKeys = Object.keys(state.history.slotCache);
    if (cacheKeys.length <= HISTORY_PAYLOAD_CACHE_MAX_ENTRIES) {
      return;
    }
    cacheKeys
      .sort((left, right) => {
        const leftEntry = state.history.slotCache[left];
        const rightEntry = state.history.slotCache[right];
        return Number(leftEntry?.lastAccessedAt || leftEntry?.fetchedAt || 0)
          - Number(rightEntry?.lastAccessedAt || rightEntry?.fetchedAt || 0);
      })
      .slice(0, cacheKeys.length - HISTORY_PAYLOAD_CACHE_MAX_ENTRIES)
      .forEach((key) => {
        delete state.history.slotCache[key];
      });
  }

  function getCachedHistoryPayload(historyTarget) {
    if (!historyTarget) {
      return null;
    }
    if (!state.snapshotMode) {
      return getLiveHistoryCacheEntry(historyTarget.cacheKey)?.payload || null;
    }
    const directPayload = state.history.slotCache[historyTarget.cacheKey];
    if (directPayload) {
      return directPayload;
    }
    if (!historyTarget.slot) {
      return null;
    }
    return state.history.slotCache[getHistoryCacheKey(historyTarget.slot, { includeWindow: false })] || null;
  }

  function invalidateHistoryCaches() {
    if (state.snapshotMode) {
      return;
    }
    state.history.generation = Number(state.history.generation || 0) + 1;
    state.history.slotCache = {};
    state.history.inFlight = {};
    state.history.panelFreshness = null;
    state.history.panelRequestToken += 1;
    resetHeatmapHistoryCache();
  }

  function updateHistoryStatusGeneration(payload) {
    const collector = payload?.collector || {};
    const marker = JSON.stringify([
      Boolean(payload?.available),
      collector.last_success_at || "",
      collector.last_completed_at || "",
    ]);
    const previousMarker = state.history.statusGenerationMarker;
    const changed = previousMarker !== null && previousMarker !== marker;
    if (changed) {
      invalidateHistoryCaches();
    }
    state.history.statusGenerationMarker = marker;
    return changed;
  }

  function markHistoryCachesStale(error) {
    const errorMessage = error?.message || String(error || "Refresh failed");
    Object.values(state.history.slotCache || {}).forEach((entry) => {
      if (entry && entry.generation === state.history.generation) {
        entry.requiresRevalidation = true;
      }
    });
    if (state.history.panelFreshness?.fetchedAt) {
      state.history.panelFreshness = {
        state: "stale",
        fetchedAt: state.history.panelFreshness.fetchedAt,
        error: errorMessage,
      };
    }
    if (
      state.heatmap.generation === state.history.generation
      && Object.keys(state.heatmap.histories || {}).length > 0
    ) {
      state.heatmap.freshness = "stale";
      state.heatmap.error = errorMessage;
    }
  }

  function historyPayloadUnavailableDetail(payload) {
    if (payload?.available === false) {
      return payload.detail || "History data is unavailable.";
    }
    if (payload?.histories && typeof payload.histories === "object") {
      const unavailable = Object.values(payload.histories)
        .find((entry) => entry?.available === false);
      if (unavailable) {
        return unavailable.detail || "History is missing for some of these bays.";
      }
    }
    return null;
  }

  function fetchLiveHistoryPayload(historyTarget) {
    const generation = state.history.generation;
    const requestKey = `${generation}|${historyTarget.cacheKey}`;
    const existingRequest = state.history.inFlight[requestKey];
    if (existingRequest) {
      return existingRequest;
    }
    const request = (async () => {
      try {
        const payload = await fetchJson(historyTarget.fetchUrl);
        const unavailableDetail = historyPayloadUnavailableDetail(payload);
        if (unavailableDetail) {
          throw new Error(unavailableDetail);
        }
        if (state.history.generation === generation) {
          storeLiveHistoryPayload(historyTarget.cacheKey, payload);
        }
        return payload;
      } finally {
        if (state.history.inFlight[requestKey] === request) {
          delete state.history.inFlight[requestKey];
        }
      }
    })();
    state.history.inFlight[requestKey] = request;
    return request;
  }

  function savedSmartIdentityMatchesLive(slot, liveSlot) {
    if (!smartDiskIdentity(slot) || !smartDiskIdentity(liveSlot)) return false;
    // InventoryService._smart_disk_identity uses the first populated strong
    // field, stripped and lowercased. Saved candidates can omit secondaries
    // that the live snapshot independently backfills. Keep this compatibility
    // check separate from the exact cache keys and request-generation fences.
    const fields = ["serial", "logical_unit_id", "gptid"];
    const saved = fields.map((field) => String(slot[field] || "").trim().toLowerCase());
    const live = fields.map((field) => String(liveSlot[field] || "").trim().toLowerCase());
    const primary = saved.findIndex(Boolean);
    if (primary < 0 || primary !== live.findIndex(Boolean) || saved[primary] !== live[primary]) return false;
    // An equal primary must not conceal contradictory populated strong fields.
    return saved.every((value, index) => !value || !live[index] || value === live[index]);
  }

  function getStorageViewSmartCacheKey(view, slot) {
    if (state.storageViewsOutdated || !smartSnapshotMatchesSelection()) return null;
    if (Number.isInteger(slot.snapshot_slot) && !storageViewSlotIsManualOnly(slot)
      && (!view.backing_enclosure_id || view.backing_enclosure_id === state.snapshot.selected_enclosure_id)) {
      const liveSlot = getSlotById(slot.snapshot_slot);
      if (!savedSmartIdentityMatchesLive(slot, liveSlot)) return null;
      // The same disk may already have a live read or a batch owner when the
      // saved view catches up. Offline copies have separate preloaded data.
      if (!state.snapshotMode && getLiveBackedStorageViewSlot(view, slot)) return getSmartCacheKey(liveSlot);
    }
    const systemPart = state.snapshot.selected_system_id || state.selectedSystemId || "system";
    const identity = smartDiskIdentity(slot);
    return identity ? `${systemPart}|storage-view|${view.id}|${view.backing_enclosure_id || ""}|${slot.slot_index}|${identity}` : null;
  }

  function buildStorageViewHistoryContextSlot(view, slot) {
    if (!view || !slot) {
      return null;
    }
    const liveEnclosureId = view.backing_enclosure_id || currentLiveEnclosureId();
    const usesLiveSlotHistory = Number.isInteger(slot.snapshot_slot) && !storageViewSlotIsManualOnly(slot)
      && storageViewSlotBayInEnclosure(slot, liveEnclosureId);
    const identitySlot = (state.storageViewsOutdated && getLiveBackedStorageViewSlot(view, slot)) || slot;
    return {
      slot: usesLiveSlotHistory ? slot.snapshot_slot : slot.slot_index,
      slot_label: slot.slot_label,
      device_name: identitySlot.device_name || null,
      serial: identitySlot.serial || null,
      logical_unit_id: identitySlot.logical_unit_id || identitySlot.multipath?.lunid || null,
      persistent_id_label: identitySlot.persistent_id_label || null,
      gptid: identitySlot.gptid || null,
      enclosure_id: usesLiveSlotHistory
        ? (liveEnclosureId || `${view.id}`)
        : `storage-view:${view.id}`,
      enclosure_label: usesLiveSlotHistory
        ? (view.backing_enclosure_label || view.label || null)
        : view.label,
      enclosure_name: view.label || null,
      history_scope_label: view.label || null,
      history_source_label: usesLiveSlotHistory ? (view.backing_enclosure_label || null) : null,
    };
  }

  function storageViewHistoryParams(view) {
    const params = buildSelectionParams();
    if (view?.source === "selected_enclosure_snapshot" && view.backing_enclosure_id) {
      params.set("enclosure_id", view.backing_enclosure_id);
    }
    return params;
  }

  function getSelectedHistoryTarget() {
    if (state.mappingReadback) return null;
    const selectedStorageView = getSelectedStorageViewRuntime();
    const storageViewSlot = selectedStorageView ? getSelectedStorageViewRuntimeSlot(state.selectedSlot) : null;
    const windowHours = currentHistoryWindowHours();
    if (selectedStorageView) {
      if (!storageViewSlot) return null;
      if (state.storageViewsOutdated && !getLiveBackedStorageViewSlot(selectedStorageView, storageViewSlot)) return null;
      if (selectedStorageView.source === "inventory_binding" && slotOccupancy(storageViewSlot) === "unknown") return null;
      const slot = buildStorageViewHistoryContextSlot(selectedStorageView, storageViewSlot);
      const params = storageViewHistoryParams(selectedStorageView);
      if (Number.isInteger(windowHours)) {
        params.set("window_hours", String(windowHours));
      }
      const baseUrl = `/api/storage-views/${encodeURIComponent(selectedStorageView.id)}/slots/${storageViewSlot.slot_index}/history`;
      return {
        slot,
        cacheKey: getHistoryCacheKey(slot),
        fetchUrl: params.toString() ? `${baseUrl}?${params.toString()}` : baseUrl,
      };
    }

    const slot = getSlotById(state.selectedSlot);
    if (!slot) {
      return null;
    }
    const url = new URL(buildScopedUrl(`/api/slots/${slot.slot}/history`), window.location.origin);
    if (Number.isInteger(windowHours)) {
      url.searchParams.set("window_hours", String(windowHours));
    }
    return {
      slot,
      cacheKey: getHistoryCacheKey(slot),
      fetchUrl: `${url.pathname}${url.search}`,
    };
  }

  function getSmartSummaryEntry(slot) {
    if (!slot || !getSmartCacheKey(slot)) return null;
    const liveEntry = state.smartSummaries[getSmartCacheKey(slot)] || null;
    if (liveEntry) {
      return liveEntry;
    }
    const preloadedBySlot = getPreloadedSmartSummariesForEnclosureId(slot.enclosure_id || currentLiveEnclosureId());
    const preloadedSummary =
      preloadedBySlot[String(slot.slot)] ||
      preloadedBySlot[slot.slot] ||
      null;
    if (!preloadedSummary) {
      return null;
    }
    return {
      loading: false,
      refreshing: false,
      data: preloadedSummary,
      requestedAt: 0,
      generation: state.smartSummaryGeneration,
    };
  }

  function getStorageViewSmartSummaryEntry(view, slot) {
    if (!view || !slot || !getStorageViewSmartCacheKey(view, slot)) return null;
    const liveEntry = state.smartSummaries[getStorageViewSmartCacheKey(view, slot)] || null;
    if (liveEntry) {
      return liveEntry;
    }
    const preloadedSummary =
      state.preloadedStorageViewSmartSummaries?.[view.id]?.[String(slot.slot_index)] ||
      state.preloadedStorageViewSmartSummaries?.[view.id]?.[slot.slot_index] ||
      null;
    if (!preloadedSummary) {
      return null;
    }
    return {
      loading: false,
      refreshing: false,
      data: preloadedSummary,
      requestedAt: 0,
      generation: state.smartSummaryGeneration,
    };
  }

  function currentSmartPrefetchScopeKey() {
    const systemPart = state.snapshot.selected_system_id || state.selectedSystemId || "system";
    const enclosurePart = state.snapshot.selected_enclosure_id || state.selectedEnclosureId || "all-enclosures";
    return `${systemPart}|${enclosurePart}`;
  }

  function smartSummaryAgeMs(entry) {
    const requestedAt = Number(entry?.requestedAt) || 0;
    if (requestedAt <= 0) {
      return Number.POSITIVE_INFINITY;
    }
    return Date.now() - requestedAt;
  }

  function isSmartEntryCurrent(entry) {
    // A retryable "still refreshing" answer is shown, never kept as data (#1144).
    return Boolean(entry?.data) && !entry.transient && smartSummaryAgeMs(entry) <= SMART_SUMMARY_CACHE_TTL_MS;
  }

  // A "still refreshing" answer is asked again after the server's Retry-After, not on every render.
  function smartEntryNeedsRead(entry) {
    return !isSmartEntryInFlight(entry) && !isSmartEntryCurrent(entry)
      && !(entry?.transient && Date.now() < entry.retryNotBefore);
  }

  // The new owner of a read. `readAt` is when the shown reading was taken, `requestedAt` when it was last asked for.
  function startSmartRead(cacheKey) {
    const entry = state.smartSummaries[cacheKey];
    const data = entry?.transient && !entry.readAt ? null : entry?.data || null;
    const owner = {
      loading: !data,
      refreshing: Boolean(data),
      data,
      readAt: data ? entry.readAt : undefined,
      keptAfter: entry?.keptAfter,
      wasBusy: Boolean(entry?.transient),
      requestedAt: Date.now(),
      generation: state.smartSummaryGeneration,
    };
    state.smartSummaries[cacheKey] = owner;
    return owner;
  }

  // Stores the outcome of a read, unless another read owns the disk by now. Only an
  // answer is a reading (#1999): a failed read keeps the last one with its own time.
  function settleSmartRead(cacheKey, owner, data, error = null, timeoutMs = SMART_SUMMARY_REQUEST_TIMEOUT_MS) {
    if (state.smartSummaries[cacheKey] !== owner) return false;
    const now = Date.now();
    const failure = error ? smartSummaryFailureMessage(error, timeoutMs) : data ? null : "SMART prefetch returned no data for this slot.";
    const reading = globalThis.AppSmartFormatters?.mergeSmartReading?.(owner.data, data) || data || owner.data;
    if (reading?.health_read_at && !state.paintPending) {
      state.paintPending = true;
      window.requestAnimationFrame(() => { state.paintPending = false; paintSmartBays(); renderSummary(); if (state.search) renderSearchSummary(); });
    }
    state.smartSummaries[cacheKey] = {
      loading: false,
      refreshing: false,
      data: reading || { available: false, message: failure },
      readAt: reading?.health_read_at || (data ? now : owner.readAt),
      requestedAt: data?.polledAt ?? now,
      generation: owner.generation,
      ...(failure && owner.data ? { keptAfter: failure } : {}),
      ...(isSmartSummaryTimeout(error) ? { timedOut: true, timeoutMs } : {}),
      ...(busyReadRetryDelayMs(error) === null ? {}
        : { transient: true, retryNotBefore: now + Math.min(300_000, Math.max(1000, error.retryAfterSeconds * 1000)) }),
    };
    return true;
  }

  // Each attempt gets its own native deadline: a hung read must not keep
  // ownership of its bay (#1161). Wall-clock steps do not end it early.
  function smartSummaryRequestSignal(timeoutMs = SMART_SUMMARY_REQUEST_TIMEOUT_MS) {
    const page = state.smartReadController?.signal;
    if (!page) return AbortSignal.timeout(timeoutMs);
    if (AbortSignal.any) return AbortSignal.any([AbortSignal.timeout(timeoutMs), page]);
    const ctrl = new AbortController();
    const stop = () => { window.clearTimeout(timer); ctrl.abort(page.reason); };
    const timer = window.setTimeout(() => { page.removeEventListener("abort", stop); ctrl.abort(new DOMException("signal timed out", "TimeoutError")); }, timeoutMs);
    if (page.aborted) stop();
    else page.addEventListener("abort", stop, { once: true });
    return ctrl.signal;
  }

  function isSmartSummaryTimeout(error) {
    return error?.name === "TimeoutError";
  }

  function smartSummaryFailureMessage(error, timeoutMs = SMART_SUMMARY_REQUEST_TIMEOUT_MS) {
    if (isSmartSummaryTimeout(error)) {
      return `SMART did not answer within ${Math.round(timeoutMs / 1000)} s, so its details are unavailable.`;
    }
    return error?.message || String(error);
  }

  function isSmartEntryInFlight(entry) {
    // A queued entry only carries tooltip feedback: no request owns it yet, so it
    // must stay eligible for the batch it is waiting on.
    if (!entry || entry.queued || (!entry.loading && !entry.refreshing)) {
      return false;
    }
    // The request deadline settles loading state. Wall-clock cache age must
    // not release a live owner, including chunks reserved by an active batch.
    return true;
  }

  function candidateSlotsForSmartPrefetch() {
    return (state.snapshot.slots || []).filter((slot) => {
      if (!slot.present || !getSmartCacheKey(slot)) {
        return false;
      }
      if (!slot.device_name && !(Array.isArray(slot.smart_device_names) && slot.smart_device_names.length)) {
        return false;
      }
      return smartEntryNeedsRead(getSmartSummaryEntry(slot));
    });
  }

  function updateSmartPrefetchViews() {
    if (state.heatmap.enabled) {
      renderGrid();
      return;
    }
    const profile = buildViewProfile();
    const slotCount = currentLayoutSlotCount();
    const usesStaticGeometry =
      profile.faceStyle === "top-loader" ||
      profile.faceStyle === "unifi-drive" ||
      profile.faceStyle === "nvme-carrier" ||
      profile.faceStyle === "boot-devices" ||
      slotCount <= 2;
    if (!usesStaticGeometry) {
      applyChassisDriveScale(profile);
    }
    if (state.selectedSlot !== null) {
      renderDetail();
    }
    if (state.hoveredSlot !== null) {
      refreshHoveredTooltip();
    }
  }

  function shouldUseSingleSmartPrefetchRequest(slots) {
    if (SMART_PREFETCH_STRATEGY === "single") {
      return true;
    }
    if (SMART_PREFETCH_STRATEGY === "chunked") {
      return false;
    }
    return slots.length <= SMART_PREFETCH_SINGLE_THRESHOLD;
  }

  async function requestSmartBatchForSlots(slots, isCurrent = () => true, wave = null) {
    const read = () => sendScopedRequest("/api/slots/smart-batch", {
      method: "POST",
      signal: smartSummaryRequestSignal(SMART_BATCH_REQUEST_TIMEOUT_MS),
      smartPickup: { background: true, kind: "batch", wave },
      body: JSON.stringify({
        slots: slots.map((slot) => slot.slot),
        max_concurrency: Math.min(SMART_BATCH_REQUEST_MAX_CONCURRENCY, slots.length),
      }),
    });
    const alreadyBusy = slots.filter((slot) => slot.owner?.wasBusy);
    // One timeout retry per batch, independent of the existing 503 budget.
    let retriedTimeout = false;
    return retryBusyRead(async () => {
      try {
        return await read();
      } catch (error) {
        if (!isSmartSummaryTimeout(error) || retriedTimeout || !isCurrent()) throw error;
        retriedTimeout = true;
        await waitMs(1000);
        if (!isCurrent()) throw error;
        return read();
      }
    }, {
      isCurrent,
      limit: alreadyBusy.length === slots.length ? 0 : undefined,
      onRetry(attempt, _delay, error) {
        // A 503 retries only the new bays. Settle the others under their
        // original owners so a later reply cannot overwrite another read.
        if (attempt !== 1 || !alreadyBusy.length) return;
        applySmartPrefetchError(alreadyBusy, error);
        slots = slots.filter((slot) => !slot.owner?.wasBusy);
      },
    });
  }

  function applySmartPrefetchPayload(slots, payload, error = null) {
    const summaries = new Map((payload.summaries || []).map((item) => [item.slot, item.summary]));
    const pickups = slots.map(({ slot, cacheKey, owner }) => {
      const data = summaries.get(slot);
      if (!settleSmartRead(cacheKey, owner, data, error, SMART_BATCH_REQUEST_TIMEOUT_MS)) return;
      const entry = state.smartSummaries[cacheKey];
      return data?.pickup?.then(next => {
        if (!next || !settleSmartRead(cacheKey, entry, { ...next, polledAt: entry.requestedAt })) return false;
        if (getSelectedLiveSlot()?.slot === slot) renderDetail();
        if (state.hoveredSlot === slot) refreshHoveredTooltip();
        return true;
      });
    });
    if (pickups.some(Boolean)) Promise.all(pickups).then(updated => {
      if (state.heatmap.enabled && updated.some(Boolean)) scheduleHeatmapTileOverlayRefresh();
    });
  }

  function applySmartPrefetchError(slots, error) {
    applySmartPrefetchPayload(slots, {}, error);
  }

  function logSmartPrefetchFailure(message, error, options = {}) {
    const detail = error?.message || String(error);
    const transientFetchFailure =
      error?.name === "AbortError" ||
      isSmartSummaryTimeout(error) ||
      detail === "Failed to fetch" ||
      detail === "Load failed" ||
      detail.includes("NetworkError");
    if (options.fallback || transientFetchFailure) {
      console.debug(message, error);
      return;
    }
    console.error(message, error);
  }

  async function runSmartPrefetch(runToken, scopeKey, isLastAttempt = false) {
    const isCurrent = () => runToken === state.smartPrefetchToken && scopeKey === state.smartPrefetchScopeKey;
    if (!isCurrent()) {
      return;
    }
    state.smartPrefetchRunning = true;
    const slots = candidateSlotsForSmartPrefetch().map((slot) => ({ slot: slot.slot, cacheKey: getSmartCacheKey(slot), owner: null }));
    const fail = (failedSlots, message, error) => {
      logSmartPrefetchFailure(message, error, { fallback: busyReadRetryDelayMs(error) !== null });
      applySmartPrefetchError(failedSlots, error);
    };

    try {
      slots.forEach((slot) => {
        slot.owner = startSmartRead(slot.cacheKey);
      });
      if (slots.length) updateSmartPrefetchViews();

      const chunkedFetch = async () => {
        const waiting = [];
        for (let index = 0; index < slots.length; index += SMART_PREFETCH_CHUNK_SIZE) {
          waiting.push(slots.slice(index, index + SMART_PREFETCH_CHUNK_SIZE));
        }

        const processNextChunk = async () => {
          while (waiting.length && isCurrent()) {
            const chunk = waiting.shift();
            try {
              const payload = await requestSmartBatchForSlots(chunk, isCurrent, runToken);
              if (!isCurrent()) return;
              applySmartPrefetchPayload(chunk, payload);
            } catch (error) {
              if (!isCurrent()) return;
              // A server that is still refreshing gives every other chunk the same answer: skip them.
              const unsent = busyReadRetryDelayMs(error) === null ? [] : waiting.splice(0).flat();
              fail([...chunk, ...unsent], "SMART prefetch failed", error);
            }
            updateSmartPrefetchViews();
          }
        };

        const workerCount = Math.min(SMART_PREFETCH_BATCH_CONCURRENCY, waiting.length);
        await Promise.all(Array.from({ length: workerCount }, () => processNextChunk()));
      };

      if (!slots.length || !shouldUseSingleSmartPrefetchRequest(slots)) {
        await chunkedFetch();
        return;
      }
      try {
        const payload = await requestSmartBatchForSlots(slots, isCurrent, runToken);
        if (!isCurrent()) return;
        applySmartPrefetchPayload(slots, payload);
        updateSmartPrefetchViews();
      } catch (error) {
        // Chunks must not repeat an exhausted timeout or a "still refreshing" answer (#1144).
        if (SMART_PREFETCH_STRATEGY === "single" || isSmartSummaryTimeout(error) || busyReadRetryDelayMs(error) !== null) {
          if (!isCurrent()) return;
          fail(slots, "SMART prefetch single-request path failed", error);
          updateSmartPrefetchViews();
        } else {
          logSmartPrefetchFailure("SMART prefetch single-request path failed; retrying chunked path", error, {
            fallback: true,
          });
          await chunkedFetch();
        }
      }
    } finally {
      if (isCurrent()) {
        state.smartPrefetchRunning = false;
        // Bays that were busy never start the next run themselves.
        if (candidateSlotsForSmartPrefetch().some((slot) => !getSmartSummaryEntry(slot)?.transient)) {
          scheduleSmartPrefetch();
        } else {
          completeUiPerfSmart(scopeKey);
          if (!isLastAttempt) readBusySmartLater((state.snapshot.slots || []).map(getSmartSummaryEntry), isCurrent, () => scheduleSmartPrefetch(true));
        }
      }
    }
  }

  // The next refresh, a click or a hover reads the disks that were busy. With
  // automatic refresh off there may be none of these, so ask one more time after a longer pause.
  function readBusySmartLater(entries, isCurrent, read, kind = "live") {
    if (!isCurrent()) return;
    const pending = state.busySmartReads ||= {};
    if (pending[kind]) window.clearTimeout(pending[kind].timer);
    delete pending[kind];
    const busyUntil = entries.reduce((latest, entry) => (entry?.transient ? Math.max(latest, entry.retryNotBefore) : latest), 0);
    if (!busyUntil) return;
    // Keep one deadline per source. The existing visibility and refresh
    // controls resume it without starting a timer per disk or per toggle.
    const due = Math.max(Date.now() + SMART_BUSY_PAUSE_MS, busyUntil + 1000);
    const task = { timer: null, resume };
    pending[kind] = task;
    function resume() {
      if (task.timer !== null) window.clearTimeout(task.timer);
      task.timer = null;
      if (!isCurrent()) {
        delete pending[kind];
        return;
      }
      if (state.autoRefresh || globalThis.document?.hidden) return;
      const remaining = due - Date.now();
      if (remaining > 0) {
        task.timer = window.setTimeout(resume, remaining);
        return;
      }
      delete pending[kind];
      read();
    }
    resume();
  }

  function smartPrefetchPending() {
    return Boolean(state.smartPrefetchTimerId) || Boolean(state.smartPrefetchRunning);
  }

  // A bay covered by a queued or running batch prefetch shows "Loading..." and
  // waits for it, instead of racing it with a per-bay SMART request.
  function ensureSmartSummaryOnInteraction(slot) {
    if (state.snapshotMode || !slot) {
      return Promise.resolve();
    }
    const cacheKey = getSmartCacheKey(slot);
    if (!cacheKey) return;
    const entry = state.smartSummaries[cacheKey];
    if (isSmartEntryInFlight(entry)) return Promise.resolve();
    const settled = isSmartEntryCurrent(entry);
    const coveredByPrefetch = !settled
      && smartPrefetchPending()
      && candidateSlotsForSmartPrefetch().some((candidate) => candidate.slot === slot.slot);
    if (!coveredByPrefetch) {
      return ensureSmartSummary(slot);
    }
    if (!entry?.data && !entry?.queued && !isSmartEntryInFlight(entry)) {
      // queued, not loading in flight: the tooltip formatters read loading, while
      // candidateSlotsForSmartPrefetch keeps the bay in the batch that owns it.
      state.smartSummaries[cacheKey] = {
        loading: true,
        refreshing: false,
        queued: true,
        data: null,
        requestedAt: Date.now(),
        generation: state.smartSummaryGeneration,
      };
    }
    refreshHoveredTooltip();
    return Promise.resolve();
  }

  function scheduleSmartPrefetch(isLastAttempt = false) {
    if (state.snapshotMode) {
      return;
    }
    if (state.smartPrefetchTimerId) {
      window.clearTimeout(state.smartPrefetchTimerId);
      state.smartPrefetchTimerId = null;
    }
    const scopeKey = currentSmartPrefetchScopeKey();
    if (state.smartPrefetchRunning && state.smartPrefetchScopeKey === scopeKey) {
      return;
    }
    const runToken = state.smartPrefetchToken + 1;
    state.smartPrefetchToken = runToken;
    state.smartPrefetchScopeKey = scopeKey;
    state.smartPrefetchTimerId = window.setTimeout(() => {
      state.smartPrefetchTimerId = null;
      void runSmartPrefetch(runToken, scopeKey, isLastAttempt);
    }, SMART_PREFETCH_DELAY_MS);
  }

  function firstSesTarget(slot) {
    if (!Array.isArray(slot?.ssh_ses_targets)) {
      return null;
    }
    return slot.ssh_ses_targets.find((target) => target && (target.ssh_host || target.ses_device)) || null;
  }

  function formatSesHostValue(slot) {
    const host = firstSesTarget(slot)?.ssh_host;
    return host || "n/a";
  }

  // SES health reads "OK (0x11 0x00 0x00 0x00)": byte 0 is the status code
  // (low four bits) plus predicted-failure 0x40, disabled 0x20 and swap 0x10
  // (SES-3 table 72); other text passes through. Appliance text on every grid
  // render: match only the positioned byte tail, and cap the shown value.
  function formatSlotHealth(value) {
    if (value === null || value === undefined) {
      return value;
    }
    const text = String(value).trim();
    const open = text.endsWith(")") ? text.lastIndexOf("(") : -1;
    const bytes = open >= 0 && text.length - open <= 40
      ? text.slice(open).match(/^\((0x[0-9a-f]{2})\s+0x[0-9a-f]{2}\s+0x[0-9a-f]{2}\s+0x[0-9a-f]{2}\)$/i)
      : null;
    let shown = text;
    if (bytes) {
      const common = Number.parseInt(bytes[1], 16);
      if ((common & 0x0f) === 0x05) {
        return "Empty bay";
      }
      const parts = [text.slice(0, open).trim() || "Unknown"];
      if (common & 0x40) parts.push("predicted failure");
      if (common & 0x20) parts.push("disabled");
      if (common & 0x10) parts.push("reseated or replaced");
      shown = parts.join(", ");
    }
    return shown.length > 160 ? `${shown.slice(0, 159)}\u2026` : shown;
  }

  function slotHealthTitle(value) {
    const text = value === null || value === undefined ? "" : String(value).trim();
    const open = text.endsWith(")") ? text.lastIndexOf("(") : -1;
    if (open < 0 || text.length - open > 40 || !/^\(0x[0-9a-f]{2}(?:\s+0x[0-9a-f]{2}){3}\)$/i.test(text.slice(open))) {
      return "";
    }
    const name = text.slice(0, open).trim();
    const shownName = name.length > 120 ? `${name.slice(0, 119)}\u2026` : name;
    return `Enclosure status: ${shownName ? `${shownName} ` : ""}${text.slice(open)}`;
  }

  function formatSesStateValue(slot) {
    const flags = [];
    if (slot?.raw_status?.ses_hot_spare) {
      flags.push("Hot Spare");
    }
    if (slot?.raw_status?.ses_do_not_remove) {
      flags.push("Do Not Remove");
    }
    if (slot?.raw_status?.ses_predicted_failure) {
      flags.push("Predicted Failure");
    }
    if (slot?.raw_status?.ses_fault_sensed) {
      flags.push("Fault Sensed");
    }
    if (slot?.raw_status?.ses_fault_requested) {
      flags.push("Fault Requested");
    }
    if (slot?.raw_status?.ses_disabled) {
      flags.push("Disabled");
    }
    if (slot?.raw_status?.ses_swapped) {
      flags.push("Reseated or replaced");
    }
    return flags.length ? flags.join(", ") : "n/a";
  }

  function shouldShowSasTransportFields(slot, smartEntry) {
    const transport = String(smartEntry?.data?.transport_protocol || "").toLowerCase();
    if (transport.includes("sas")) {
      return true;
    }
    if (transport.includes("nvme") || transport.includes("ata") || transport.includes("sata")) {
      return false;
    }
    // An observed SATA disk log beats a bay's SAS expander path address.
    if (smartEntry?.data?.sata_phy_events?.length) {
      return false;
    }

    return Boolean(
      smartEntry?.data?.logical_unit_id ||
      smartEntry?.data?.sas_address ||
      smartEntry?.data?.attached_sas_address ||
      smartEntry?.data?.negotiated_link_rate ||
      slot?.logical_unit_id ||
      slot?.sas_address ||
      slot?.raw_status?.attached_sas_address ||
      slot?.multipath?.lunid
    );
  }

  function formatSasPortCounter(value) {
    if (!Number.isInteger(value) || value < 0 || value > 0xffffffff) {
      return "not reported";
    }
    return value === 0xffffffff ? `${value} (saturated)` : String(value);
  }

  function renderSasPortCounters(slot, smartEntry) {
    if (!shouldShowSasTransportFields(slot, smartEntry)) {
      return "";
    }
    const ports = Array.isArray(smartEntry?.data?.sas_ports)
      ? smartEntry.data.sas_ports.filter((row) => row && Number.isInteger(row.port) && row.port >= 0 && row.port <= 65535
        && Number.isInteger(row.phy) && row.phy >= 0 && row.phy <= 255)
      : [];
    if (!ports.length) {
      return kvRow("SAS port counters", smartEntry?.loading ? "Loading..." : "not reported");
    }
    return ports.map((row) => kvRow(`SAS port ${row.port} PHY ${row.phy}`, [
      `Attached type: ${row.attached_type || "not reported"}`,
      `Attached reason: ${row.attached_reason || "not reported"}`,
      `Rate: ${row.negotiated_link_rate || "not reported"}`,
      `Invalid DWORD: ${formatSasPortCounter(row.invalid_dword_count)}`,
      `Running disparity: ${formatSasPortCounter(row.running_disparity_error_count)}`,
      `Loss of DWORD sync: ${formatSasPortCounter(row.loss_of_dword_synchronization_count)}`,
      `PHY reset problem: ${formatSasPortCounter(row.phy_reset_problem_count)}`,
    ].join("; "))).join("") + kvRow("SAS counter scope",
      "Cumulative totals from smartctl disk port log. Disk-to-expander link only, not upstream cables. No timestamps or change rate.");
  }

  function formatSataPhyCounter(row) {
    if (![2, 4, 6, 8].includes(row.size) || typeof row.value !== "string"
      || !/^(0|[1-9][0-9]{0,19})$/.test(row.value)) {
      return "not reported";
    }
    const value = BigInt(row.value);
    const maximum = (1n << BigInt(8 * row.size)) - 1n;
    if (value > maximum) return "not reported";
    return value === maximum ? `${row.value} (saturated)` : row.value;
  }

  function renderSataPhyEvents(smartEntry) {
    const transport = String(smartEntry?.data?.transport_protocol || "").toLowerCase();
    if (transport.includes("sas") || transport.includes("nvme")) return "";
    const events = Array.isArray(smartEntry?.data?.sata_phy_events)
      ? smartEntry.data.sata_phy_events.filter((row) => row && Number.isInteger(row.id)
        && row.id > 0 && row.id <= 0x8fff && !(row.id & ~0x8fff) && [2, 4, 6, 8].includes(row.size))
      : [];
    if (!transport.includes("ata") && !events.length) return "";
    if (!events.length) {
      return kvRow("SATA PHY events", smartEntry?.loading ? "Loading..." : "not reported");
    }
    return events.map((row) => kvRow(`SATA PHY event 0x${row.id.toString(16).padStart(4, "0")}`,
      `${row.name || "Event name not reported"}: ${formatSataPhyCounter(row)}`)).join("")
      + kvRow("SATA counter scope", "Cumulative totals from smartctl disk-side SATA PHY event log. Not expander counters. No timestamps or change rate.");
  }

  function heatmapMetricDefinitions() {
    return [
      {
        id: "attention_score",
        label: "Attention Score",
        shortLabel: "Score",
        fixedRange: [0, 100],
        value: (entry, entries, evaluation) => computeAttentionScore(entry, entries, evaluation),
        format: (value) => `${Math.round(value)}`,
      },
      {
        id: "temperature_c",
        label: "Temperature",
        shortLabel: "Temp",
        historyMetrics: ["temperature_c"],
        value: (entry, _entries, evaluation) => heatmapMetricNumber(entry, "temperature_c", entry.slot?.temperature_c, evaluation),
        format: (value) => `${Math.round(value)} C`,
      },
      {
        id: "temperature_delta_c",
        label: "Temperature vs View Average",
        shortLabel: "Delta",
        fixedRange: [-10, 10], // #1103: 1 C stays near neutral
        historyMetrics: ["temperature_c"],
        value: (entry, entries, evaluation) => computeTemperatureDelta(entry, entries, evaluation),
        format: (value) => `${value >= 0 ? "+" : ""}${roundHeatmapValue(value)} C`,
      },
      {
        id: "power_on_hours",
        label: "Power-On Hours",
        shortLabel: "Hours",
        historyMetrics: ["power_on_hours"],
        value: (entry, _entries, evaluation) => heatmapMetricNumber(entry, "power_on_hours", null, evaluation),
        format: (value) => `${Math.round(value).toLocaleString()} hr`,
      },
      {
        id: "bytes_read",
        label: "Lifetime Read",
        shortLabel: "Read",
        historyMetrics: ["bytes_read"],
        value: (entry, _entries, evaluation) => heatmapMetricNumber(entry, "bytes_read", null, evaluation),
        format: (value) => formatMetricBytes(value) || "0 B",
      },
      {
        id: "bytes_written",
        label: "Lifetime Write",
        shortLabel: "Write",
        historyMetrics: ["bytes_written"],
        value: (entry, _entries, evaluation) => heatmapMetricNumber(entry, "bytes_written", null, evaluation),
        format: (value) => formatMetricBytes(value) || "0 B",
      },
      {
        id: "read_rate",
        label: "Read Rate",
        shortLabel: "Read/hr",
        requiresHistory: true,
        historyMetrics: ["bytes_read"],
        value: (entry, _entries, evaluation) => heatmapHistoryRate(entry, "bytes_read", evaluation),
        format: (value) => formatHistoryRateValue(value),
      },
      {
        id: "write_rate",
        label: "Write Rate",
        shortLabel: "Write/hr",
        requiresHistory: true,
        historyMetrics: ["bytes_written"],
        value: (entry, _entries, evaluation) => heatmapHistoryRate(entry, "bytes_written", evaluation),
        format: (value) => formatHistoryRateValue(value),
      },
      {
        id: "annualized_bytes_read",
        label: "Annualized Read",
        shortLabel: "Read/yr",
        historyMetrics: ["annualized_bytes_read"],
        value: (entry, _entries, evaluation) => heatmapAnnualizedRead(entry, evaluation),
        format: (value) => {
          const formatted = formatMetricBytes(value);
          return formatted ? `${formatted}/yr` : "0 B/yr";
        },
      },
      {
        id: "annualized_bytes_written",
        label: "Annualized Write",
        shortLabel: "Write/yr",
        historyMetrics: ["annualized_bytes_written"],
        value: (entry, _entries, evaluation) => heatmapAnnualizedWrite(entry, evaluation),
        format: (value) => {
          const formatted = formatMetricBytes(value);
          return formatted ? `${formatted}/yr` : "0 B/yr";
        },
      },
      {
        id: "read_write_ratio",
        label: "Read/Write Ratio",
        shortLabel: "R/W",
        fixedRange: [-4, 4],
        historyMetrics: ["bytes_read", "bytes_written"],
        value: (entry, _entries, evaluation) => heatmapReadWriteRatio(entry, evaluation),
        format: (value) => formatReadWriteRatioValue(value),
      },
      {
        id: "endurance_used_percent",
        label: "Endurance Used",
        shortLabel: "Used",
        fixedRange: [0, 100],
        value: (entry) => heatmapSmartNumber(entry, "endurance_used_percent"),
        format: (value) => `${Math.round(value)}% used`,
      },
      {
        id: "endurance_remaining_percent",
        label: "Endurance Remaining",
        shortLabel: "Remain",
        polarity: "low",
        fixedRange: [0, 100],
        value: (entry) => heatmapSmartNumber(entry, "endurance_remaining_percent"),
        format: (value) => `${Math.round(value)}% left`,
      },
      {
        id: "estimated_remaining_bytes_written",
        label: "Estimated TBW Left",
        shortLabel: "TBW Left",
        polarity: "low",
        value: (entry) => heatmapSmartNumber(entry, "estimated_remaining_bytes_written"),
        format: (value) => formatMetricBytes(value) || "0 B",
      },
      {
        id: "media_errors",
        label: "Media Errors",
        shortLabel: "Media",
        value: (entry) => heatmapSmartNumber(entry, "media_errors"),
        format: (value) => Math.round(value).toLocaleString(),
      },
      {
        id: "predictive_errors",
        label: "Predictive Errors",
        shortLabel: "Predict",
        value: (entry) => heatmapSmartNumber(entry, "predictive_errors"),
        format: (value) => Math.round(value).toLocaleString(),
      },
      {
        id: "interface_crc_errors",
        label: "Interface CRC Errors",
        shortLabel: "CRC",
        value: (entry) => heatmapSmartNumber(entry, "interface_crc_errors"),
        format: (value) => Math.round(value).toLocaleString(),
      },
      {
        id: "unsafe_shutdowns",
        label: "Unsafe Shutdowns",
        shortLabel: "Unsafe",
        value: (entry) => heatmapSmartNumber(entry, "unsafe_shutdowns"),
        format: (value) => Math.round(value).toLocaleString(),
      },
    ];
  }

  function heatmapMetricContextText(metricId) {
    if (metricId === "attention_score") {
      return "Score 0-100: hotter than its neighbours, SMART errors, and heavy writes all add points. Hover a bay to see why.";
    }
    if (metricId === "temperature_c") {
      return "Degrees Celsius. Colours use the drive's SMART thresholds when reported, else the defaults in the legend.";
    }
    if (metricId === "temperature_delta_c") {
      return "Degrees Celsius vs the view average, coloured from -10 to +10 C. Compare peer bays, then check vendor thresholds.";
    }
    return "";
  }

  function heatmapMetricDefinition(metricId = state.heatmap.metric) {
    return heatmapMetricDefinitions().find((metric) => metric.id === metricId) || heatmapMetricDefinitions()[0];
  }

  function normalizeHeatmapMetricSelection() {
    if (!heatmapMetricDefinitions().some((metric) => metric.id === state.heatmap.metric)) {
      state.heatmap.metric = HEATMAP_DEFAULT_METRIC;
    }
  }

  function normalizeHeatmapScaleSensitivity(value) {
    const numeric = Number(value);
    if (!Number.isFinite(numeric)) {
      return HEATMAP_DEFAULT_SCALE_SENSITIVITY;
    }
    return Math.max(HEATMAP_MIN_SCALE_SENSITIVITY, Math.min(HEATMAP_MAX_SCALE_SENSITIVITY, numeric));
  }

  function formatHeatmapScaleSensitivity(value) {
    return `${Math.round(normalizeHeatmapScaleSensitivity(value) * 100)}%`;
  }

  function heatmapMetricSupportsTimeline(metric = heatmapMetricDefinition()) {
    return Array.isArray(metric?.historyMetrics) && metric.historyMetrics.length > 0;
  }

  function heatmapTimelineActive(metricId = state.heatmap.metric) {
    const metric = heatmapMetricDefinition(metricId);
    return state.heatmap.historyMode === HEATMAP_HISTORY_MODE_TIMELINE && heatmapMetricSupportsTimeline(metric);
  }

  function heatmapMetricNeedsHistory(metricId = state.heatmap.metric) {
    const metric = heatmapMetricDefinition(metricId);
    return Boolean(metric.requiresHistory || HEATMAP_HISTORY_METRIC_IDS.has(metric.id) || heatmapTimelineActive(metric.id));
  }

  function currentHeatmapWindowHours() {
    return state.heatmap.timeframeHours === null ? null : Number(state.heatmap.timeframeHours) || DEFAULT_HISTORY_TIMEFRAME_HOURS;
  }

  function heatmapHistoryMetricNames(metricId = state.heatmap.metric) {
    const metric = heatmapMetricDefinition(metricId);
    if (Array.isArray(metric.historyMetrics) && metric.historyMetrics.length) {
      return [...new Set(metric.historyMetrics)];
    }
    return [];
  }

  function heatmapSmartNumber(entry, fieldName, fallback = null) {
    // An unread SMART field has no value, and no inventory value stands in.
    if (!entry || !heatmapEntryOccupied(entry) || smartFieldNotRead(entry.smartEntry, fieldName)) {
      return null;
    }
    return nullableMetricNumber(entry.smartEntry?.data?.[fieldName]) ?? nullableMetricNumber(fallback);
  }

  function heatmapMetricNumber(entry, fieldName, fallback = null, evaluation = null) {
    if (evaluation?.timelineActive) {
      return heatmapTimelineSampleValue(entry, fieldName, evaluation.playbackTimestampMs);
    }
    return heatmapSmartNumber(entry, fieldName, fallback);
  }

  function heatmapAnnualizedBytes(entry, fieldName) {
    if (fieldName === "bytes_read") {
      const storedValue = heatmapSmartNumber(entry, "annualized_bytes_read");
      if (Number.isFinite(storedValue)) {
        return storedValue;
      }
    }
    const totalBytes = heatmapSmartNumber(entry, fieldName);
    const powerOnHours = heatmapSmartNumber(entry, "power_on_hours");
    return computeAnnualizedBytes(totalBytes, powerOnHours);
  }

  function heatmapAnnualizedRead(entry, evaluation = null) {
    if (evaluation?.timelineActive) {
      return heatmapMetricNumber(entry, "annualized_bytes_read", null, evaluation);
    }
    return heatmapAnnualizedBytes(entry, "bytes_read");
  }

  function heatmapAnnualizedWrite(entry, evaluation = null) {
    if (evaluation?.timelineActive) {
      return heatmapMetricNumber(entry, "annualized_bytes_written", null, evaluation);
    }
    return heatmapSmartNumber(entry, "annualized_bytes_written");
  }

  function heatmapReadWriteRatio(entry, evaluation = null) {
    if (!entry || !heatmapEntryOccupied(entry)) {
      return null;
    }
    const bytesRead = heatmapMetricNumber(entry, "bytes_read", null, evaluation);
    const bytesWritten = heatmapMetricNumber(entry, "bytes_written", null, evaluation);
    if (!Number.isFinite(bytesRead) || !Number.isFinite(bytesWritten)) {
      return null;
    }
    if (bytesRead <= 0 && bytesWritten <= 0) {
      return 0;
    }
    if (bytesWritten <= 0) {
      return 8;
    }
    if (bytesRead <= 0) {
      return -8;
    }
    return Math.log2(bytesRead / bytesWritten);
  }

  function formatReadWriteRatioValue(value) {
    const numeric = nullableMetricNumber(value);
    if (!Number.isFinite(numeric)) {
      return "n/a";
    }
    if (Math.abs(numeric) < 0.05) {
      return "1:1";
    }
    const ratio = 2 ** numeric;
    const formattedRatio = ratio >= 100 ? ratio.toFixed(0) : ratio >= 10 ? ratio.toFixed(1) : ratio.toFixed(2);
    if (numeric >= 0) {
      return `${formattedRatio}:1 R/W`;
    }
    const inverse = 1 / ratio;
    const formattedInverse = inverse >= 100 ? inverse.toFixed(0) : inverse >= 10 ? inverse.toFixed(1) : inverse.toFixed(2);
    return `1:${formattedInverse} R/W`;
  }

  function roundHeatmapValue(value) {
    const numeric = nullableMetricNumber(value);
    if (!Number.isFinite(numeric)) {
      return "n/a";
    }
    const abs = Math.abs(numeric);
    const digits = abs >= 100 ? 0 : abs >= 10 ? 1 : 2;
    return numeric.toFixed(digits);
  }

  function heatmapTimelineMetricSamples(entry, metricName) {
    return Array.isArray(entry?.historyPayload?.metrics?.[metricName])
      ? entry.historyPayload.metrics[metricName]
      : [];
  }

  function heatmapPreparedTimelineSamples(entry, metricName) {
    const payload = entry?.historyPayload;
    if (!payload || typeof payload !== "object") {
      return [];
    }
    let payloadCache = heatmapSampleCache.get(payload);
    if (!payloadCache) {
      payloadCache = new Map();
      heatmapSampleCache.set(payload, payloadCache);
    }
    if (payloadCache.has(metricName)) {
      return payloadCache.get(metricName);
    }
    const prepared = heatmapTimelineMetricSamples(entry, metricName)
      .map((sample) => ({
        timestampMs: sampleTimestampMs(sample),
        value: nullableMetricNumber(sample?.value),
      }))
      .filter((sample) => Number.isFinite(sample.timestampMs) && Number.isFinite(sample.value))
      .sort((left, right) => left.timestampMs - right.timestampMs);
    payloadCache.set(metricName, prepared);
    return prepared;
  }

  function nearestPreparedTimelineSampleIndex(samples, timestampMs) {
    if (!Number.isFinite(timestampMs) || !Array.isArray(samples) || !samples.length) {
      return -1;
    }
    let low = 0;
    let high = samples.length - 1;
    while (low < high) {
      const mid = Math.floor((low + high) / 2);
      if (samples[mid].timestampMs < timestampMs) {
        low = mid + 1;
      } else {
        high = mid;
      }
    }
    const candidate = samples[low];
    const previous = low > 0 ? samples[low - 1] : null;
    if (previous && Math.abs(previous.timestampMs - timestampMs) <= Math.abs(candidate.timestampMs - timestampMs)) {
      return low - 1;
    }
    return low;
  }

  function nearestPreparedTimelineSample(samples, timestampMs) {
    const index = nearestPreparedTimelineSampleIndex(samples, timestampMs);
    return index >= 0 ? samples[index] : null;
  }

  function heatmapTimelineSampleValue(entry, metricName, timestampMs) {
    const selected = nearestPreparedTimelineSample(
      heatmapPreparedTimelineSamples(entry, metricName),
      timestampMs
    );
    return selected ? selected.value : null;
  }

  function heatmapTimelineSamplesAscending(entry, metricName) {
    return heatmapPreparedTimelineSamples(entry, metricName);
  }

  function heatmapTimelineRateAt(entry, metricName, timestampMs) {
    const samples = heatmapTimelineSamplesAscending(entry, metricName);
    if (!Number.isFinite(timestampMs) || samples.length < 2) {
      return null;
    }
    const selectedIndex = nearestPreparedTimelineSampleIndex(samples, timestampMs);
    if (selectedIndex <= 0) {
      return null;
    }
    const previous = samples[selectedIndex - 1];
    const current = samples[selectedIndex];
    const previousValue = previous?.value;
    const currentValue = current?.value;
    const previousTimestamp = previous?.timestampMs;
    const currentTimestamp = current?.timestampMs;
    if (
      !Number.isFinite(previousValue)
      || !Number.isFinite(currentValue)
      || currentValue < previousValue
      || isHistoryCounterScaleDiscontinuity(metricName, previousValue, currentValue)
      || !Number.isFinite(previousTimestamp)
      || !Number.isFinite(currentTimestamp)
      || currentTimestamp <= previousTimestamp
    ) {
      return null;
    }
    const elapsedHours = (currentTimestamp - previousTimestamp) / 3600000;
    return elapsedHours > 0 ? (currentValue - previousValue) / elapsedHours : null;
  }

  function heatmapPlaybackTimeline(entries, metric) {
    if (!heatmapMetricSupportsTimeline(metric)) {
      return [];
    }
    const selectedView = getSelectedStorageViewRuntime();
    const scopePart = selectedView
      ? `view:${selectedView.id}`
      : `live:${state.selectedSystemId || ""}:${state.selectedEnclosureId || ""}`;
    const cacheKey = [
      scopePart,
      metric.id,
      currentHeatmapWindowHours() ?? "all",
      state.heatmap.scopeKey || "snapshot",
      state.snapshot?.generated_at || state.snapshot?.last_updated || "",
    ].join("|");
    if (state.heatmap.timelineCacheKey === cacheKey && Array.isArray(state.heatmap.timelineCache)) {
      return state.heatmap.timelineCache;
    }
    const timestamps = new Set();
    const metricNames = heatmapHistoryMetricNames(metric.id);
    entries.forEach((entry) => {
      metricNames.forEach((metricName) => {
        heatmapPreparedTimelineSamples(entry, metricName).forEach((sample) => {
          timestamps.add(sample.timestampMs);
        });
      });
    });
    const timeline = [...timestamps].sort((left, right) => left - right);
    state.heatmap.timelineCacheKey = cacheKey;
    state.heatmap.timelineCache = timeline;
    return timeline;
  }

  function normalizeHeatmapPlaybackIndex(timeline) {
    if (!timeline.length) {
      state.heatmap.playbackIndex = null;
      return null;
    }
    const maxIndex = timeline.length - 1;
    const requested = state.heatmap.playbackIndex === null || state.heatmap.playbackIndex === undefined
      ? NaN
      : Number(state.heatmap.playbackIndex);
    const nextIndex = Number.isInteger(requested)
      ? Math.max(0, Math.min(maxIndex, requested))
      : maxIndex;
    state.heatmap.playbackIndex = nextIndex;
    return nextIndex;
  }

  function formatHeatmapPlaybackLabel(timestampMs, index, total) {
    if (!Number.isFinite(timestampMs) || !total) {
      return "No samples";
    }
    const samplePart = `${index + 1}/${total}`;
    return `${samplePart} ${formatTimestamp(new Date(timestampMs).toISOString())}`;
  }

  function heatmapHistoryRate(entry, metricName, evaluation = null) {
    if (!entry || !heatmapEntryOccupied(entry)) {
      return null;
    }
    const samples = entry.historyPayload?.metrics?.[metricName] || [];
    if (evaluation?.timelineActive) {
      return heatmapTimelineRateAt(entry, metricName, evaluation.playbackTimestampMs);
    }
    return computeHistoryCounterAverage(
      metricName,
      samples,
      currentHeatmapWindowHours(),
      currentHistoryReferenceTimestampMs()
    );
  }

  function heatmapEntryOccupied(entry) {
    const slot = entry?.slot || {};
    const storageViewSlot = entry?.storageViewSlot || null;
    const slotState = String(slot.state || storageViewSlot?.state || "").toLowerCase();
    // An unread bay holds no known disk, whatever its saved assignment says.
    if (slotState === "empty" || slot.presence_known === false) {
      return false;
    }
    if (slot.device_name || slot.serial || slot.pool_name || ["healthy", "identify", "fault", "unmapped"].includes(slotState)) {
      return true;
    }
    if (storageViewSlot) {
      const storageState = String(storageViewSlot.state || "").toLowerCase();
      if (storageState === "empty") {
        return false;
      }
      return Boolean(storageViewSlot.device_name || storageViewSlot.serial || storageViewSlot.pool_name);
    }
    return false;
  }

  function heatmapSlotState(entry) {
    if (entry?.smartEntry?.data?.health_read_at) return diskHealthView(entry.slot || entry.storageViewSlot, entry.smartEntry.data, state.snapshotExportMeta?.generated_at).state;
    return String(entry?.slot?.state || entry?.storageViewSlot?.state || "unknown").toLowerCase();
  }

  function heatmapTemperatureAverage(entries, evaluation = null) {
    const values = entries
      .map((candidate) => heatmapMetricNumber(candidate, "temperature_c", candidate.slot?.temperature_c, evaluation))
      .filter((candidateValue) => Number.isFinite(candidateValue));
    return values.length
      ? values.reduce((sum, candidateValue) => sum + candidateValue, 0) / values.length
      : null;
  }

  function buildAttentionScoreContext(entries) {
    const temperatureValues = [];
    const annualizedWrites = [];
    entries.forEach((entry) => {
      const temperature = heatmapSmartNumber(entry, "temperature_c", entry.slot?.temperature_c);
      if (Number.isFinite(temperature)) {
        temperatureValues.push(temperature);
      }
      const write = heatmapSmartNumber(entry, "annualized_bytes_written");
      if (Number.isFinite(write) && write > 0) {
        annualizedWrites.push({ entry, value: write });
      }
    });
    annualizedWrites.sort((left, right) => left.value - right.value);
    const annualizedWriteIndexByEntry = new Map();
    annualizedWrites.forEach((item, index) => annualizedWriteIndexByEntry.set(item.entry, index));
    return {
      temperatureAverage: temperatureValues.length
        ? temperatureValues.reduce((sum, value) => sum + value, 0) / temperatureValues.length
        : null,
      annualizedWrites,
      annualizedWriteIndexByEntry,
    };
  }

  function attentionPeerWriteMedian(entry, context) {
    const values = context?.annualizedWrites || [];
    const removedIndex = context?.annualizedWriteIndexByEntry?.get(entry);
    const removesValue = Number.isInteger(removedIndex);
    const peerCount = values.length - (removesValue ? 1 : 0);
    if (peerCount < 3) {
      return null;
    }
    let medianIndex = Math.floor(peerCount / 2);
    if (removesValue && removedIndex <= medianIndex) {
      medianIndex += 1;
    }
    return values[medianIndex]?.value ?? null;
  }

  function computeTemperatureDelta(entry, entries, evaluation = null) {
    const value = heatmapMetricNumber(entry, "temperature_c", entry.slot?.temperature_c, evaluation);
    if (!Number.isFinite(value)) {
      return null;
    }
    const average = Object.prototype.hasOwnProperty.call(evaluation || {}, "temperatureAverage")
      ? evaluation.temperatureAverage
      : heatmapTemperatureAverage(entries, evaluation);
    if (!Number.isFinite(average)) {
      return null;
    }
    return value - average;
  }

  function countRisk(value, lowStep, highStep, highCap) {
    const numeric = nullableMetricNumber(value);
    if (!Number.isFinite(numeric) || numeric <= 0) {
      return 0;
    }
    return Math.min(highCap, numeric >= highStep ? highCap : lowStep);
  }

  // The SMART fields the Attention Score weighs. When one of them was not
  // read, a low score is not evidence of low risk. The two temperature
  // thresholds are weighed too, but are not risk readings on their own.
  function attentionScoreInputState(data) {
    const inputs = [
      "smart_health_status", "temperature_c", "endurance_used_percent", "endurance_remaining_percent",
      "media_errors", "predictive_errors", "non_medium_errors", "read_error_count", "uncorrected_read_errors",
      "write_error_count", "uncorrected_write_errors", "interface_crc_errors", "unsafe_shutdowns",
      "annualized_bytes_written",
    ];
    const thresholds = ["warning_temperature_c", "critical_temperature_c"];
    const unread = Array.isArray(data?.unread_fields) ? data.unread_fields : [];
    return {
      notRead: [...inputs, ...thresholds].some((field) => unread.includes(field)),
      anyRead: inputs.some((field) => ![null, undefined, ""].includes(data?.[field])),
    };
  }

  function computeAttentionScore(entry, entries, evaluation = null) {
    if (!entry || !heatmapEntryOccupied(entry)) {
      return { value: null, reasons: [] };
    }
    const data = entry.smartEntry?.data || {};
    const reasons = [];
    let score = 0;

    const slotState = heatmapSlotState(entry);
    if (slotState === "fault") {
      score += 30;
      reasons.push("slot fault state");
    } else if (slotState === "unmapped") {
      score += 18;
      reasons.push("unmapped disk");
    } else if (slotState === "unknown") {
      score += 12;
      reasons.push("unknown slot state");
    } else if (slotState === "identify") {
      score += 5;
      reasons.push("identify active");
    }

    let unavailableScore = 0;
    if (entry.smartEntry?.data?.available === false || (entry.smartEntry && !entry.smartEntry.loading && data.message && !data.available)) {
      unavailableScore = 10;
      score += unavailableScore;
      reasons.push("SMART unavailable");
    }

    const health = String(data.smart_health_status || "").trim().toLowerCase();
    if (health && !["passed", "pass", "ok", "healthy", "n/a"].includes(health)) {
      score += 35;
      reasons.push(`SMART ${formatSmartHealthStatusValue(entry.smartEntry)}`);
    }

    const temperature = heatmapSmartNumber(entry, "temperature_c", entry.slot?.temperature_c);
    const warningTemp = nullableMetricNumber(data.warning_temperature_c);
    const criticalTemp = nullableMetricNumber(data.critical_temperature_c);
    if (Number.isFinite(temperature) && Number.isFinite(criticalTemp) && temperature >= criticalTemp) {
      score += 40;
      reasons.push(`at critical temp ${Math.round(temperature)} C`);
    } else if (Number.isFinite(temperature) && Number.isFinite(warningTemp) && temperature >= warningTemp) {
      score += 24;
      reasons.push(`at warning temp ${Math.round(temperature)} C`);
    } else if (Number.isFinite(temperature) && temperature >= 45) {
      score += 15;
      reasons.push(`${Math.round(temperature)} C`);
    } else if (Number.isFinite(temperature) && temperature >= 40) {
      score += 8;
      reasons.push(`${Math.round(temperature)} C`);
    }

    const attentionContext = evaluation?.annualizedWrites
      ? evaluation
      : buildAttentionScoreContext(entries);
    const tempDelta = computeTemperatureDelta(entry, entries, attentionContext);
    if (Number.isFinite(tempDelta) && tempDelta >= 8) {
      score += 12;
      reasons.push(`${roundHeatmapValue(tempDelta)} C over view avg`);
    } else if (Number.isFinite(tempDelta) && tempDelta >= 5) {
      score += 7;
      reasons.push(`${roundHeatmapValue(tempDelta)} C over view avg`);
    }

    const used = nullableMetricNumber(data.endurance_used_percent);
    const remaining = nullableMetricNumber(data.endurance_remaining_percent);
    if (Number.isFinite(used) && used >= 90) {
      score += 35;
      reasons.push(`${Math.round(used)}% endurance used`);
    } else if (Number.isFinite(used) && used >= 75) {
      score += 22;
      reasons.push(`${Math.round(used)}% endurance used`);
    } else if (Number.isFinite(used) && used >= 50) {
      score += 10;
      reasons.push(`${Math.round(used)}% endurance used`);
    }
    if (Number.isFinite(remaining) && remaining <= 10) {
      score += 35;
      reasons.push(`${Math.round(remaining)}% endurance remaining`);
    } else if (Number.isFinite(remaining) && remaining <= 25) {
      score += 22;
      reasons.push(`${Math.round(remaining)}% endurance remaining`);
    }

    const mediaRisk = countRisk(data.media_errors, 10, 10, 24);
    if (mediaRisk) {
      score += mediaRisk;
      reasons.push(`${data.media_errors} media errors`);
    }
    const predictiveRisk = countRisk(data.predictive_errors, 12, 5, 28);
    if (predictiveRisk) {
      score += predictiveRisk;
      reasons.push(`${data.predictive_errors} predictive errors`);
    }
    const nonMediumRisk = countRisk(data.non_medium_errors, 6, 50, 14);
    if (nonMediumRisk) {
      score += nonMediumRisk;
      reasons.push(`${data.non_medium_errors} non-medium errors`);
    }
    const readErrorValue = nullableMetricNumber(data.read_error_count) ?? nullableMetricNumber(data.uncorrected_read_errors);
    const writeErrorValue = nullableMetricNumber(data.write_error_count) ?? nullableMetricNumber(data.uncorrected_write_errors);
    const readErrorRisk = countRisk(readErrorValue, 8, 10, 18);
    if (readErrorRisk) {
      score += readErrorRisk;
      reasons.push(`${readErrorValue} read errors`);
    }
    const writeErrorRisk = countRisk(writeErrorValue, 8, 10, 18);
    if (writeErrorRisk) {
      score += writeErrorRisk;
      reasons.push(`${writeErrorValue} write errors`);
    }
    const crcRisk = countRisk(data.interface_crc_errors, 5, 100, 16);
    if (crcRisk) {
      score += crcRisk;
      reasons.push(`${data.interface_crc_errors} CRC errors`);
    }
    const unsafeRisk = countRisk(data.unsafe_shutdowns, 3, 20, 10);
    if (unsafeRisk) {
      score += unsafeRisk;
      reasons.push(`${data.unsafe_shutdowns} unsafe shutdowns`);
    }

    const annualizedWrite = heatmapSmartNumber(entry, "annualized_bytes_written");
    const median = attentionPeerWriteMedian(entry, attentionContext);
    if (Number.isFinite(annualizedWrite) && Number.isFinite(median)) {
      if (median > 0 && annualizedWrite >= median * 4) {
        score += 15;
        reasons.push("write pace high vs peers");
      } else if (median > 0 && annualizedWrite >= median * 2) {
        score += 8;
        reasons.push("write pace above peers");
      }
    }

    const value = Math.max(0, Math.min(100, Math.round(score)));
    const inputs = attentionScoreInputState(data);
    if (!inputs.notRead) {
      return { value, reasons: reasons.slice(0, 4) };
    }
    // Read fault evidence keeps its score; with no risk input read and no
    // such evidence there is nothing to score, and 0 would read as low risk.
    if (!inputs.anyRead && !Number.isFinite(temperature) && score - unavailableScore <= 0) {
      return { value: null, reasons: [], missingText: "not scored: SMART inputs not read" };
    }
    return { value, reasons: [...reasons.slice(0, 3), "SMART inputs not read"] };
  }

  // Why a bay has no heat-map value, when that is known: the metric says so,
  // or the SMART field it shows was reported but could not be read.
  function heatmapMissingText(metric, entry, rawResult, evaluation) {
    if (rawResult && typeof rawResult === "object" && rawResult.missingText) {
      return rawResult.missingText;
    }
    if (evaluation?.timelineActive || metric?.requiresHistory) {
      return null;
    }
    const fields = Array.isArray(metric?.historyMetrics) && metric.historyMetrics.length ? metric.historyMetrics : [metric?.id];
    return smartFieldNotRead(entry?.smartEntry, ...fields) ? "not read" : null;
  }

  function heatmapLiveEntry(slot) {
    const historyPayload = state.heatmap.histories[String(slot.slot)] || (
      state.snapshotMode
        ? getCachedHistoryPayload({ slot, cacheKey: getHistoryCacheKey(slot) })
        : null
    );
    return {
      key: String(slot.slot),
      slot,
      smartEntry: getSmartSummaryEntry(slot),
      historyPayload,
    };
  }

  function heatmapStorageViewEntry(view, storageViewSlot) {
    const liveSlot = getLiveBackedStorageViewSlot(view, storageViewSlot);
    if (!liveSlot && state.storageViewsOutdated) {
      const index = storageViewSlot.slot_index;
      return {
        key: String(index),
        slot: { slot: index, slot_label: storageViewSlot.slot_label, present: false, presence_known: false, state: "unknown" },
        storageViewSlot: null, liveSlot: null, smartEntry: null, historyPayload: null,
      };
    }
    const historySlot = buildStorageViewHistoryContextSlot(view, storageViewSlot);
    const historyPayload = state.heatmap.histories[String(storageViewSlot.slot_index)] || (
      state.snapshotMode && historySlot
        ? getCachedHistoryPayload({ slot: historySlot, cacheKey: getHistoryCacheKey(historySlot) })
        : null
    );
    const slotLike = liveSlot
      ? { ...liveSlot, slot_label: storageViewSlot.slot_label || liveSlot.slot_label }
      : {
          ...storageViewSlot,
          slot: storageViewSlot.slot_index,
          present: slotOccupancy(storageViewSlot) === "present",
          presence_known: slotOccupancy(storageViewSlot) !== "unknown",
        };
    return {
      key: String(storageViewSlot.slot_index),
      slot: slotLike,
      storageViewSlot: liveSlot && state.storageViewsOutdated ? null : storageViewSlot,
      liveSlot,
      smartEntry: getStorageViewSmartSummaryEntry(view, storageViewSlot) || (liveSlot ? getSmartSummaryEntry(liveSlot) : null),
      historyPayload,
    };
  }

  function currentHeatmapEntries() {
    const selectedView = getSelectedStorageViewRuntime();
    if (selectedView) {
      return (selectedView.slots || []).map((slot) => heatmapStorageViewEntry(selectedView, slot));
    }
    return (state.snapshot.slots || []).map((slot) => heatmapLiveEntry(slot));
  }

  function buildHeatmapContext() {
    if (!state.heatmap.enabled) {
      return { enabled: false };
    }
    normalizeHeatmapMetricSelection();
    const metric = heatmapMetricDefinition();
    const entries = currentHeatmapEntries();
    const timelineActive = heatmapTimelineActive(metric.id);
    const playbackTimeline = timelineActive ? heatmapPlaybackTimeline(entries, metric) : [];
    const playbackIndex = timelineActive ? normalizeHeatmapPlaybackIndex(playbackTimeline) : null;
    const playbackTimestampMs = Number.isInteger(playbackIndex) ? playbackTimeline[playbackIndex] : null;
    const evaluation = {
      timelineActive,
      playbackIndex,
      playbackTimestampMs,
      playbackTimeline,
    };
    if (metric.id === "attention_score") {
      Object.assign(evaluation, buildAttentionScoreContext(entries));
    } else if (metric.id === "temperature_delta_c") {
      evaluation.temperatureAverage = heatmapTemperatureAverage(entries, evaluation);
    }
    const temperatureBands = metric.id === "temperature_c";
    const records = new Map();
    const numericValues = [];

    entries.forEach((entry) => {
      const isEmptySlot = heatmapSlotState(entry) === "empty" || String(entry?.storageViewSlot?.state || "").toLowerCase() === "empty";
      const rawResult = isEmptySlot ? null : metric.value(entry, entries, evaluation);
      const value = typeof rawResult === "object" && rawResult !== null ? rawResult.value : rawResult;
      const numericValue = nullableMetricNumber(value);
      const hasDiskIdentity = Boolean(entry?.slot?.device_name || entry?.slot?.serial || entry?.slot?.pool_name || entry?.storageViewSlot?.device_name || entry?.storageViewSlot?.serial || entry?.storageViewSlot?.pool_name);
      const reasons = typeof rawResult === "object" && rawResult !== null && Array.isArray(rawResult.reasons)
        ? rawResult.reasons
        : [];
      const record = {
        entry,
        value: hasDiskIdentity && Number.isFinite(numericValue) ? numericValue : null,
        reasons,
        missingText: isEmptySlot ? null : heatmapMissingText(metric, entry, rawResult, evaluation),
      };
      if (temperatureBands && Number.isFinite(record.value)) {
        record.thresholds = resolveHeatmapTemperatureThresholds(entry?.smartEntry?.data, entry?.slot);
        record.band = heatmapTemperatureBand(record.value, record.thresholds);
      }
      records.set(entry.key, record);
      if (Number.isFinite(record.value)) {
        numericValues.push(record.value);
      }
    });

    const fixedRange = Array.isArray(metric.fixedRange) ? metric.fixedRange : null;
    const min = fixedRange ? fixedRange[0] : (numericValues.length ? Math.min(...numericValues) : null);
    const max = fixedRange ? fixedRange[1] : (numericValues.length ? Math.max(...numericValues) : null);
    return {
      enabled: true,
      metric,
      entries,
      records,
      min,
      max,
      sensitivity: state.heatmap.sensitivity,
      temperatureBands,
      bandSummary: temperatureBands ? summarizeHeatmapTemperatureBands(records) : null,
      valueCount: numericValues.length,
      timelineActive,
      playbackIndex,
      playbackTimestampMs,
      playbackTimeline,
    };
  }

  function heatmapIntensity(record, context) {
    if (!record || !Number.isFinite(record.value) || !Number.isFinite(context.min) || !Number.isFinite(context.max)) {
      return null;
    }
    const span = context.max - context.min;
    let intensity = span > 0 ? (record.value - context.min) / span : (record.value === 0 ? 0 : 0.72);
    if (context.metric.polarity === "low") {
      intensity = 1 - intensity;
    }
    const sensitivity = normalizeHeatmapScaleSensitivity(context.sensitivity);
    intensity = 0.5 + ((intensity - 0.5) * sensitivity);
    return Math.max(0, Math.min(1, intensity));
  }

  function interpolateRgb(start, end, amount) {
    return start.map((component, index) => Math.round(component + ((end[index] - component) * amount)));
  }

  function heatmapRgbForIntensity(intensity) {
    const clamped = Math.max(0, Math.min(1, Number(intensity) || 0));
    const blue = [47, 110, 187];
    const green = [44, 171, 103];
    const amber = [215, 182, 43];
    const red = [210, 74, 74];
    if (clamped <= 0.3) {
      return interpolateRgb(blue, green, clamped / 0.3);
    }
    if (clamped <= 0.68) {
      return interpolateRgb(green, amber, (clamped - 0.3) / 0.38);
    }
    return interpolateRgb(amber, red, (clamped - 0.68) / 0.32);
  }

  // #1103: absolute bands; drive SMART ratings win over the defaults (wiki
  // Heat Map Mode).
  function heatmapTemperatureBandDefinitions() {
    return [
      { id: "cool", label: "Cool", rgb: [47, 110, 187], alpha: 0.72 },
      { id: "normal", label: "Normal", rgb: [44, 171, 103], alpha: 0.66 },
      { id: "warm", label: "Warm", rgb: [215, 182, 43], alpha: 0.72 },
      { id: "warning", label: "Warning", rgb: [245, 130, 40], alpha: 0.8 },
      { id: "critical", label: "Critical", rgb: [218, 50, 50], alpha: 0.82 },
    ];
  }

  function heatmapTemperatureDefaultProfiles() {
    return {
      hdd: { id: "hdd", label: "HDD defaults", cool: 30, warm: 45, warning: 50, critical: 60 },
      solid_state: { id: "solid_state", label: "SSD/NVMe defaults", cool: 30, warm: 60, warning: 70, critical: 80 },
    };
  }

  function heatmapTemperatureProfileId(data, slot) {
    const nvme = String(data?.transport_protocol || slot?.transport_protocol || "").trim().toLowerCase() === "nvme";
    return nvme || nullableMetricNumber(data?.rotation_rate_rpm) === 0 || /^nvme\d/i.test(String(slot?.device_name || "").trim())
      ? "solid_state"
      : "hdd";
  }

  function heatmapTemperatureThresholdValue(value) {
    // Unreported limits arrive as 0, 255 or -128.
    const numeric = nullableMetricNumber(value);
    return numeric >= 20 && numeric <= 150 ? numeric : null;
  }

  function resolveHeatmapTemperatureThresholds(data, slot) {
    const profile = heatmapTemperatureDefaultProfiles()[heatmapTemperatureProfileId(data, slot)];
    let warning = heatmapTemperatureThresholdValue(data?.warning_temperature_c);
    let critical = heatmapTemperatureThresholdValue(data?.critical_temperature_c);
    if (warning > critical && critical !== null) warning = null;
    const reported = (warning !== null) + (critical !== null);
    const gap = profile.critical - profile.warning;
    if (warning === null && critical === null) ({ warning, critical } = profile);
    else if (critical === null) critical = warning + gap;
    else if (warning === null) warning = critical - gap;
    const warm = warning - (profile.warning - profile.warm);
    return {
      cool: Math.min(profile.cool, warm), warm, warning, critical,
      source: ["default", "drive_partial", "drive"][reported], profileId: profile.id, profileLabel: profile.label,
    };
  }

  function heatmapTemperatureBand(value, thresholds) {
    const numeric = nullableMetricNumber(value);
    if (numeric === null || !thresholds) return null;
    // Classify the number the tile shows, so "50 C" never reads as warm.
    const shown = Math.round(numeric);
    const { cool, warm, warning, critical } = thresholds;
    return heatmapTemperatureBandDefinitions()[[cool, warm, warning, critical].filter((edge) => shown >= edge).length];
  }

  function heatmapTemperatureThresholdKey(thresholds) {
    return Object.values(thresholds).join("|");
  }

  function summarizeHeatmapTemperatureBands(records) {
    const groups = new Map();
    let total = 0;
    let primary = null;
    records.forEach(({ thresholds }) => {
      if (!thresholds) return;
      total += 1;
      const key = heatmapTemperatureThresholdKey(thresholds);
      const group = groups.get(key) || { thresholds, count: 0 };
      group.count += 1;
      groups.set(key, group);
      if (!primary || group.count > primary.count) primary = group;
    });
    return { total, distinctCount: groups.size, primary: primary?.thresholds || null, primaryCount: primary?.count || 0 };
  }

  function heatmapTemperatureSourceLabel(thresholds) {
    return { drive: "drive SMART thresholds", drive_partial: "one drive SMART threshold, default spacing" }[thresholds?.source]
      || thresholds?.profileLabel || "HDD defaults";
  }

  function heatmapTemperatureBandRanges({ cool, warm, warning, critical }) {
    const span = (low, next) => (next - 1 < low ? "none" : next - 1 === low ? `${low} C` : `${low}-${next - 1} C`);
    return { cool: `<${cool} C`, normal: span(cool, warm), warm: span(warm, warning), warning: span(warning, critical), critical: `${critical}+ C` };
  }

  // WCAG 2.x relative luminance and contrast ratio.
  function heatmapRelativeLuminance(rgb) {
    const [red, green, blue] = Array.from(rgb).slice(0, 3).map((component) => {
      const channel = component / 255;
      return channel <= 0.04045 ? channel / 12.92 : ((channel + 0.055) / 1.055) ** 2.4;
    });
    return Math.min(1, (0.2126 * red) + (0.7152 * green) + (0.0722 * blue));
  }

  function heatmapContrastRatio(first, second) {
    const [low, high] = [heatmapRelativeLuminance(first), heatmapRelativeLuminance(second)].sort((a, b) => a - b);
    return (high + 0.05) / (low + 0.05);
  }

  // A heat colour at `alpha` over the dark bay face (#11161a), or over `base`.
  function heatmapSurfaceRgb(rgb, alpha, base = [17, 22, 26]) {
    return Array.from(rgb).slice(0, 3).map((component, index) => Math.round((component * alpha) + (base[index] * (1 - alpha))));
  }

  // The value badge's former rgba(5, 8, 12, 0.62) chip, made opaque.
  function heatmapBadgeRgb(surfaceRgb) {
    return heatmapSurfaceRgb([5, 8, 12], 0.62, surfaceRgb);
  }

  // White or black: one reaches at least 4.58:1 on any surface (WCAG AA).
  function heatmapReadableTextRgb(surfaceRgb) {
    const [light, dark] = [[255, 255, 255], [0, 0, 0]];
    return heatmapContrastRatio(light, surfaceRgb) >= heatmapContrastRatio(dark, surfaceRgb) ? light : dark;
  }

  function resetHeatmapTile(tile) {
    if (!tile) {
      return;
    }
    tile.classList.remove("heatmap-active", "heatmap-missing");
    ["rgb", "alpha", "border-alpha", "surface-rgb", "text-rgb", "badge-rgb"]
      .forEach((name) => tile.style.removeProperty(`--heatmap-${name}`));
    if (tile.dataset) delete tile.dataset.heatmapBand;
    tile.querySelectorAll(".slot-heatmap-value").forEach((badge) => badge.remove());
  }

  function applyHeatmapToTile(tile, context, entryKey) {
    resetHeatmapTile(tile);
    if (!tile || !context?.enabled) {
      return;
    }
    const record = context.records.get(String(entryKey));
    const metric = context.metric;
    const badge = document.createElement("span");
    badge.className = "slot-heatmap-value";
    // #1123: NVMe cards show it in their head row.
    const host = tile.querySelector(".storage-view-runtime-card--nvme .storage-view-runtime-card-head") || tile;
    if (tile.classList.contains("state-empty") || !record || !Number.isFinite(record.value)) {
      tile.classList.add("heatmap-missing");
      badge.textContent = "--";
      badge.dataset.placeholder = "";
      badge.title = `${metric.label}: ${record?.missingText || "unknown"}`;
      host.appendChild(badge);
      return;
    }
    const intensity = record.band ? null : heatmapIntensity(record, context);
    if (!record.band && intensity === null) {
      tile.classList.add("heatmap-missing");
      badge.textContent = metric.format(record.value);
      host.appendChild(badge);
      return;
    }
    const rgb = record.band ? record.band.rgb : heatmapRgbForIntensity(intensity);
    const alpha = record.band ? record.band.alpha : 0.5 + (intensity * 0.25);
    // #1103: tile text sits on chips of this surface.
    const surface = heatmapSurfaceRgb(rgb, alpha);
    if (record.band && tile.dataset) tile.dataset.heatmapBand = record.band.id;
    tile.classList.add("heatmap-active");
    Object.entries({
      rgb, alpha: [alpha], "border-alpha": [record.band ? 0.9 : 0.58 + (intensity * 0.32)], "surface-rgb": surface,
      "text-rgb": heatmapReadableTextRgb(surface), "badge-rgb": heatmapBadgeRgb(surface),
    }).forEach(([name, value]) => tile.style.setProperty(`--heatmap-${name}`, value.join(", ")));
    badge.textContent = metric.format(record.value);
    badge.title = `${metric.label}: ${metric.format(record.value)}`;
    host.appendChild(badge);
  }

  function refreshHeatmapTileOverlays(context = null) {
    const heatmapContext = context || buildHeatmapContext();
    grid.querySelectorAll(".slot-tile[data-slot]").forEach((tile) => {
      applyHeatmapToTile(tile, heatmapContext, tile.dataset.slot);
    });
    renderHeatmapControls(heatmapContext);
    scheduleStateChipPlacement();
    const hoveredTile = Number.isInteger(state.hoveredSlot)
      ? Array.from(grid.querySelectorAll(".slot-tile[data-slot]"))
        .find((tile) => Number(tile.dataset.slot) === state.hoveredSlot)
      : null;
    if (hoveredTile) {
      refreshHoveredTooltip(hoveredTile);
    }
  }

  function scheduleHeatmapTileOverlayRefresh() {
    if (state.heatmap.overlayFrameId !== null) {
      cancelAnimationFrame(state.heatmap.overlayFrameId);
    }
    state.heatmap.overlayFrameId = requestAnimationFrame(() => {
      state.heatmap.overlayFrameId = null;
      refreshHeatmapTileOverlays();
    });
  }

  function heatmapTooltipLines(entryKey, context = null) {
    const heatmapContext = context || buildHeatmapContext();
    if (!heatmapContext.enabled) {
      return [];
    }
    const record = heatmapContext.records.get(String(entryKey));
    const metric = heatmapContext.metric;
    if (!record || !Number.isFinite(record.value)) {
      return [`Heat Map: ${metric.label} ${record?.missingText || "unknown"}`];
    }
    const lines = [`Heat Map: ${metric.label} ${metric.format(record.value)}`];
    if (record.band && record.thresholds) {
      lines.push(`Band: ${record.band.label} (${heatmapTemperatureSourceLabel(record.thresholds)}: warning ${record.thresholds.warning} C, critical ${record.thresholds.critical} C)`);
    }
    if (heatmapContext.timelineActive) {
      lines.push(`Sample: ${formatHeatmapPlaybackLabel(
        heatmapContext.playbackTimestampMs,
        heatmapContext.playbackIndex || 0,
        (heatmapContext.playbackTimeline || []).length
      )}`);
    }
    (record.reasons || []).forEach((reason) => {
      lines.push(`Reason: ${reason}`);
    });
    return lines;
  }

  function appendHeatmapTooltipLines(lines, entryKey, context = null) {
    if (!state.heatmap.enabled) {
      return lines;
    }
    return [...lines, ...heatmapTooltipLines(entryKey, context)];
  }

  function heatmapHistoryScopeRequest() {
    if (state.mappingReadback || (state.selectedStorageViewRuntimeId && state.storageViewsOutdated)) return null;
    if (state.snapshotMode || !state.heatmap.enabled || !heatmapMetricNeedsHistory() || !isHistoryAvailable()) {
      return null;
    }
    const selectedView = getSelectedStorageViewRuntime();
    const params = selectedView
      ? storageViewHistoryParams(selectedView)
      : buildSelectionParams();
    const windowHours = currentHeatmapWindowHours();
    const boundedWindowHours = Number.isInteger(windowHours)
      ? Math.max(1, Math.min(8760, windowHours))
      : 8760;
    params.set("window_hours", String(boundedWindowHours));
    params.set("event_limit", "0");
    params.set("metric_limit", "24");
    heatmapHistoryMetricNames().forEach((metricName) => {
      params.append("metrics", metricName);
    });
    let slotCount = 0;
    let url = "";
    if (selectedView) {
      slotCount = (selectedView.slots || []).length;
      url = `/api/storage-views/${encodeURIComponent(selectedView.id)}/history?${params.toString()}`;
    } else {
      const slots = (state.snapshot.slots || []).map((slot) => slot.slot).filter((slot) => Number.isInteger(slot));
      slotCount = slots.length;
      slots.forEach((slot) => params.append("slots", String(slot)));
      url = `/api/history/scope?${params.toString()}`;
    }
    if (!slotCount) {
      return null;
    }
    return {
      url,
      scopeKey: `${state.heatmap.metric}|${url}`,
    };
  }

  async function refreshHeatmapHistoryIfNeeded(force = false) {
    const request = heatmapHistoryScopeRequest();
    if (!request) {
      return;
    }
    const generation = state.history.generation;
    const now = Date.now();
    const hasCurrentHistories = (
      state.heatmap.scopeKey === request.scopeKey
      && state.heatmap.generation === generation
      && Object.keys(state.heatmap.histories || {}).length > 0
    );
    const currentHistoriesAreFresh = (
      hasCurrentHistories
      && state.heatmap.freshness === "fresh"
      && now - Number(state.heatmap.fetchedAt || 0) <= HISTORY_PAYLOAD_CACHE_TTL_MS
    );
    if (!force && currentHistoriesAreFresh) {
      return;
    }
    const pendingScopeKey = `${generation}|${request.scopeKey}`;
    if (state.heatmap.loading && state.heatmap.pendingScopeKey === pendingScopeKey) {
      return;
    }
    const requestToken = state.heatmap.requestToken + 1;
    state.heatmap.requestToken = requestToken;
    state.heatmap.loading = true;
    state.heatmap.pendingScopeKey = pendingScopeKey;
    state.heatmap.error = null;
    state.heatmap.freshness = hasCurrentHistories ? "refreshing" : "loading";
    renderHeatmapControls();
    try {
      const payload = await fetchJson(request.url);
      const unavailableDetail = historyPayloadUnavailableDetail(payload);
      if (unavailableDetail) {
        throw new Error(unavailableDetail);
      }
      if (requestToken !== state.heatmap.requestToken || generation !== state.history.generation) {
        return;
      }
      state.heatmap.histories = payload.histories || {};
      state.heatmap.scopeKey = request.scopeKey;
      state.heatmap.fetchedAt = Date.now();
      state.heatmap.generation = generation;
      state.heatmap.freshness = "fresh";
      state.heatmap.timelineCacheKey = null;
      state.heatmap.timelineCache = [];
      state.heatmap.error = null;
    } catch (error) {
      if (requestToken !== state.heatmap.requestToken || generation !== state.history.generation) {
        return;
      }
      state.heatmap.error = error.message || String(error);
      if (hasCurrentHistories) {
        state.heatmap.freshness = "stale";
      } else {
        state.heatmap.histories = {};
        state.heatmap.scopeKey = null;
        state.heatmap.fetchedAt = 0;
        state.heatmap.freshness = "unavailable";
      }
    } finally {
      if (requestToken === state.heatmap.requestToken) {
        state.heatmap.loading = false;
        state.heatmap.pendingScopeKey = null;
        renderGrid();
        renderHeatmapControls();
      }
    }
  }

  function resetHeatmapHistoryCache() {
    state.heatmap.histories = {};
    state.heatmap.scopeKey = null;
    state.heatmap.pendingScopeKey = null;
    state.heatmap.fetchedAt = 0;
    state.heatmap.generation = state.history.generation;
    state.heatmap.freshness = "unavailable";
    state.heatmap.loading = false;
    state.heatmap.error = null;
    state.heatmap.playbackIndex = null;
    state.heatmap.timelineCacheKey = null;
    state.heatmap.timelineCache = [];
    state.heatmap.requestToken += 1;
  }

  function renderHeatmapControls(context = null) {
    normalizeHeatmapMetricSelection();
    state.heatmap.sensitivity = normalizeHeatmapScaleSensitivity(state.heatmap.sensitivity);
    const metric = heatmapMetricDefinition();
    const supportsTimeline = heatmapMetricSupportsTimeline(metric);
    const timelineActive = heatmapTimelineActive(metric.id);
    const needsHistory = heatmapMetricNeedsHistory();
    if (heatmapToggleButton) {
      heatmapToggleButton.classList.toggle("active", state.heatmap.enabled);
      heatmapToggleButton.setAttribute("aria-pressed", state.heatmap.enabled ? "true" : "false");
    }
    if (heatmapControls) {
      heatmapControls.classList.toggle("hidden", !state.heatmap.enabled);
    }
    if (heatmapMetricSelect && !heatmapMetricSelect.options.length) {
      heatmapMetricSelect.innerHTML = heatmapMetricDefinitions()
        .map((metric) => `<option value="${escapeHtml(metric.id)}">${escapeHtml(metric.label)}</option>`)
        .join("");
    }
    if (heatmapMetricSelect) {
      heatmapMetricSelect.value = state.heatmap.metric;
    }
    if (heatmapMetricField) {
      heatmapMetricField.classList.toggle("hidden", !state.heatmap.enabled);
    }
    if (heatmapMetricContext) {
      setTextIfChanged(heatmapMetricContext, heatmapMetricContextText(metric.id));
      heatmapMetricContext.classList.toggle("hidden", !state.heatmap.enabled);
    }
    if (heatmapTimeframeField) {
      heatmapTimeframeField.classList.toggle("hidden", !state.heatmap.enabled || !needsHistory);
    }
    if (heatmapTimeframeSelect) {
      heatmapTimeframeSelect.value = currentHeatmapWindowHours() === null ? "all" : String(currentHeatmapWindowHours());
    }
    if (heatmapPlaybackField) {
      heatmapPlaybackField.classList.toggle("hidden", !state.heatmap.enabled || !supportsTimeline);
    }
    if (heatmapPlaybackSelect) {
      heatmapPlaybackSelect.value = timelineActive ? HEATMAP_HISTORY_MODE_TIMELINE : HEATMAP_HISTORY_MODE_CURRENT;
      heatmapPlaybackSelect.disabled = !supportsTimeline;
    }
    heatmapScaleField?.classList.toggle("hidden", metric.id === "temperature_c");
    if (heatmapScaleSlider) {
      heatmapScaleSlider.value = String(state.heatmap.sensitivity);
    }
    if (heatmapScaleValue) {
      heatmapScaleValue.value = formatHeatmapScaleSensitivity(state.heatmap.sensitivity);
      heatmapScaleValue.textContent = formatHeatmapScaleSensitivity(state.heatmap.sensitivity);
    }
    if (heatmapLegend) {
      heatmapLegend.classList.toggle("hidden", !state.heatmap.enabled);
    }
    if (!state.heatmap.enabled) {
      return;
    }
    const heatmapContext = context || buildHeatmapContext();
    const activeMetric = heatmapContext.metric || metric;
    const playbackTimeline = heatmapContext.playbackTimeline || [];
    const playbackIndex = Number.isInteger(heatmapContext.playbackIndex) ? heatmapContext.playbackIndex : null;
    const playbackLabel = timelineActive
      ? formatHeatmapPlaybackLabel(heatmapContext.playbackTimestampMs, playbackIndex || 0, playbackTimeline.length)
      : "Live";
    if (heatmapScrubField) {
      heatmapScrubField.classList.toggle("hidden", !state.heatmap.enabled || !timelineActive);
    }
    if (heatmapScrubSlider) {
      heatmapScrubSlider.min = "0";
      heatmapScrubSlider.max = String(Math.max(0, playbackTimeline.length - 1));
      heatmapScrubSlider.value = String(playbackIndex ?? 0);
      heatmapScrubSlider.disabled = !timelineActive || playbackTimeline.length < 2;
    }
    if (heatmapScrubValue) {
      heatmapScrubValue.value = playbackLabel;
      heatmapScrubValue.textContent = playbackLabel;
    }
    const legendBands = Boolean(heatmapContext.temperatureBands);
    heatmapLegend?.classList.toggle("heatmap-legend-banded", legendBands);
    heatmapLegend?.classList.toggle("heatmap-legend-reversed", !legendBands && activeMetric.polarity === "low");
    renderHeatmapLegendBands(legendBands ? heatmapContext.bandSummary : null);
    if (heatmapLegendMin) {
      setTextIfChanged(heatmapLegendMin, Number.isFinite(heatmapContext.min) ? activeMetric.format(heatmapContext.min) : "Low");
    }
    if (heatmapLegendMax) {
      setTextIfChanged(heatmapLegendMax, Number.isFinite(heatmapContext.max) ? activeMetric.format(heatmapContext.max) : "High");
    }
    if (heatmapLegendStatus) {
      let legendStatusText;
      let legendStatusTitle = heatmapLegendStatus.title;
      if (state.heatmap.loading && state.heatmap.freshness === "refreshing") {
        legendStatusText = "Refreshing cached history";
        legendStatusTitle = "Cached heat map values remain visible while fresh history is requested.";
      } else if (state.heatmap.loading) {
        legendStatusText = needsHistory ? `Loading ${formatHistoryWindowLabel(currentHeatmapWindowHours())}` : "Loading";
      } else if (needsHistory && state.history.loading && !state.history.checked) {
        legendStatusText = "Checking history";
        legendStatusTitle = "";
      } else if (needsHistory && !isHistoryAvailable()) {
        legendStatusText = "History unavailable";
        legendStatusTitle = state.history.detail || "The history sidecar is not available.";
      } else if (state.heatmap.error && state.heatmap.freshness === "stale") {
        legendStatusText = "Stale history - refresh failed";
        legendStatusTitle = state.heatmap.error;
      } else if (state.heatmap.error) {
        legendStatusText = "History unavailable";
        legendStatusTitle = state.heatmap.error;
      } else {
        const valueCount = heatmapContext.valueCount || 0;
        const windowLabel = needsHistory ? ` - ${formatHistoryWindowLabel(currentHeatmapWindowHours())}` : "";
        const timelineLabel = timelineActive ? ` - ${playbackLabel}` : "";
        const scaleLabel = !legendBands && state.heatmap.sensitivity !== HEATMAP_DEFAULT_SCALE_SENSITIVITY
          ? ` - scale ${formatHeatmapScaleSensitivity(state.heatmap.sensitivity)}`
          : "";
        legendStatusText = `${valueCount} value${valueCount === 1 ? "" : "s"}${windowLabel}${timelineLabel}${scaleLabel}`;
        legendStatusTitle = "";
      }
      setTextIfChanged(heatmapLegendStatus, legendStatusText);
      if (heatmapLegendStatus.title !== legendStatusTitle) {
        heatmapLegendStatus.title = legendStatusTitle;
      }
    }
  }

  function renderHeatmapLegendBands(summary) {
    heatmapLegendBands?.classList.toggle("hidden", !summary);
    heatmapLegendSource?.classList.toggle("hidden", !summary);
    if (!summary) {
      return;
    }
    const thresholds = summary.primary || resolveHeatmapTemperatureThresholds(null, null);
    const key = heatmapTemperatureThresholdKey(thresholds);
    if (heatmapLegendBands && heatmapLegendBands.dataset.bandsKey !== key) {
      const ranges = heatmapTemperatureBandRanges(thresholds);
      const bands = heatmapTemperatureBandDefinitions();
      heatmapLegendBands.dataset.bandsKey = key;
      heatmapLegendBands.innerHTML = bands.map(({ id, label }) => `<li data-band="${id}"><span aria-hidden="true"></span>${label} <b>${ranges[id]}</b></li>`).join("");
      heatmapLegendBands.querySelectorAll("span").forEach((swatch, index) => swatch.style.setProperty("--heatmap-band-rgb", bands[index].rgb.join(", ")));
    }
    const others = summary.total - summary.primaryCount;
    setTextIfChanged(heatmapLegendSource, `Bands: ${heatmapTemperatureSourceLabel(thresholds)}${summary.distinctCount > 1 && others > 0
      ? ` (${summary.primaryCount} of ${summary.total} bays). ${others === 1 ? "1 other bay has" : `${others} other bays have`} different bands; hover a bay.`
      : ""}`);
  }

  function ensureHeatmapData() {
    if (!state.heatmap.enabled) {
      return;
    }
    if (heatmapMetricNeedsHistory()) {
      void refreshHeatmapHistoryIfNeeded(false);
    }
    ensureHeatmapSmart();
  }

  // Live bays come from the shelf's batch. Slots that are no bay of the shelf on
  // screen are read through their view, no more at once than a batch may read.
  function ensureHeatmapSmart() {
    if (!state.heatmap.enabled || state.snapshotMode) return;
    const view = getSelectedStorageViewRuntime();
    const slots = view?.slots || [];
    const isLive = (slot) => Boolean(getLiveBackedStorageViewSlot(view, slot));
    if (!view || slots.some(isLive)) scheduleSmartPrefetch();
    if (view) void readStorageViewSmart(view, slots.filter((slot) => !isLive(slot)));
  }

  async function readStorageViewSmart(view, slots, isLastAttempt = false) {
    const scopeOf = () => `${state.selectedSystemId || state.snapshot?.selected_system_id || ""}|${state.selectedEnclosureId || state.snapshot?.selected_enclosure_id || ""}`;
    const scope = scopeOf(), key = `${scope}|${view.id}`;
    if (state.smartViewRun?.key === key && !state.smartViewRun.done) return;
    const entryOf = (slot) => state.smartSummaries[getStorageViewSmartCacheKey(view, slot)];
    const waiting = slots.filter((slot) => getStorageViewSmartCacheKey(view, slot) && smartEntryNeedsRead(entryOf(slot)));
    if (!waiting.length) return;
    let readsDone;
    const run = state.smartViewRun = { key, done: false, reads: new Promise((resolve) => { readsDone = resolve; }) };
    const stillViewing = () => state.heatmap.enabled && getSelectedStorageViewRuntime()?.id === view.id && scopeOf() === scope;
    const isCurrent = () => state.smartViewRun === run && stillViewing();
    const pool = state.smartViewPool ||= { active: 0, limit: STORAGE_VIEW_SMART_READS, wake: [] };
    const grab = (resolve) => (!waiting.length || !isCurrent() ? resolve(null) : pool.active < pool.limit ? (pool.active += 1, resolve(waiting.shift())) : pool.wake.push(() => grab(resolve)));
    const readNext = async () => {
      const slot = await new Promise(grab);
      if (!slot) return;
      try {
        if (isCurrent()) await ensureStorageViewSmartSummary(view, slot, { background: true, kind: "view", wave: key, after: run.reads, isCurrent: stillViewing, pool });
        if (entryOf(slot)?.transient) waiting.length = 0;
      } finally { pool.active -= 1; pool.wake.splice(0).forEach((fn) => fn()); }
    };
    try {
      await readNext(); // One slot first; reads finish before follow-ups so three connections stay free.
      await Promise.allSettled(Array.from({ length: Math.min(STORAGE_VIEW_SMART_READS, waiting.length) }, async () => { while (waiting.length && isCurrent()) await readNext(); }));
    } finally { readsDone(); run.done = true; }
    if (!isLastAttempt) readBusySmartLater(slots.map(entryOf), isCurrent, () => readStorageViewSmart(view, slots, true), "view");
  }

  function buildStorageViewTooltipLines(slot, selectedView, smartEntry, heatmapContext = null) {
    if (!slot) {
      return [];
    }
    const persistentIdText = slot.gptid ? `${persistentIdLabel(slot)}: ${slot.gptid}` : `${persistentIdLabel(slot)}: n/a`;
    const lines = [
      `${selectedView?.label || "Storage View"} • ${slot.slot_label}`,
      {
        present: slot.serial || slot.device_name || "Matched disk",
        unknown: slot.description || "Whether this slot holds a disk is not known.",
      }[slotOccupancy(slot)] || "No live disk matched",
      slot.device_name ? `Device: ${slot.device_name}` : null,
      slot.serial ? `Serial: ${slot.serial}` : "Serial: n/a",
      persistentIdText,
      slot.pool_name ? `Pool: ${slot.pool_name}` : "Pool: n/a",
      slot.vdev_name ? `Vdev: ${slot.vdev_name}` : null,
      slot.health ? `Health: ${formatSlotHealth(slot.health)}` : null,
      slot.target_system_label ? `Target: ${slot.target_system_label}` : null,
      slot.placement_key ? `Placement: ${slot.placement_key}` : null,
      getLiveBackedStorageViewSlot(selectedView, slot)?.identify_active ? "Locate light on" : null,
    ].filter(Boolean);

    appendSmartTooltipMetrics(lines, slot, smartEntry);

    const logicalUnitId = formatLogicalUnitIdValue(slot, smartEntry);
    if (logicalUnitId !== "n/a") {
      lines.push(`Logical Unit ID: ${logicalUnitId}`);
    }

    if (slot.transport_address) {
      lines.push(`Address: ${slot.transport_address}`);
    }

    const matchReasons = Array.isArray(slot.match_reasons) ? slot.match_reasons.filter(Boolean) : [];
    if (matchReasons.length) {
      lines.push(`Matched By: ${matchReasons.join(", ")}`);
    }

    if (slot.source) {
      lines.push(`Source: ${slot.source}`);
    }

    return appendHeatmapTooltipLines(lines, slot.slot_index, heatmapContext);
  }

  function buildTooltipLines(slot, smartEntry, heatmapEntryKey = slot.slot) {
    const persistentIdText = slot.gptid ? `${persistentIdLabel(slot)}: ${slot.gptid}` : `${persistentIdLabel(slot)}: n/a`;
    const poolLabel = currentPlatform() === "linux" ? "Mount" : "Pool";
    const vdevLabel = currentPlatform() === "linux" ? "Array" : "Vdev";
    const lines = [
      `${slotLocationLabel(slot)}${slot.device_name ? ` - ${slot.device_name}` : ""}`,
      slot.serial ? `Serial: ${slot.serial}` : "Serial: n/a",
      persistentIdText,
      slot.pool_name ? `${poolLabel}: ${slot.pool_name}` : `${poolLabel}: n/a`,
      slot.vdev_name ? `${vdevLabel}: ${slot.vdev_name}` : `${vdevLabel}: n/a`,
      slot.health ? `Health: ${formatSlotHealth(slot.health)}` : "Health: n/a",
    ];
    if (slot.identify_active) {
      lines.push("Locate light on");
    }

    appendSmartTooltipMetrics(lines, slot, smartEntry);

    if (currentPlatform() === "quantastor") {
      const sesHost = formatSesHostValue(slot);
      if (sesHost !== "n/a") {
        lines.push(`SES Host: ${sesHost}`);
      }
    }
    const sesState = formatSesStateValue(slot);
    if (sesState !== "n/a") {
      lines.push(`SES Flags: ${sesState}`);
    }

    return appendHeatmapTooltipLines(lines, heatmapEntryKey);
  }

  function slotNameLead(slot) {
    return slot.physical_location_known === false ? "" : "Slot ";
  }

  // What a live bay does not show; its tooltip has the rest.
  function slotAccessibleName(slot) {
    return [
      slot.health ? formatSlotHealth(slot.health).toLowerCase() : stateLabel(slot).toLowerCase(),
      slot.identify_active ? "Locate light on" : "",
    ].filter(Boolean).join(", ");
  }

  // Let the browser name the button from the text it actually renders. The
  // self reference adds the location prefix without duplicating the bay text.
  // Keep health and tooltip details in the description, not the spoken label.
  function bayName(tile, detail, lead = tile.dataset.lead) {
    const previousId = tile.id;
    tile.id = `grid-bay-${tile.dataset.slot}`;
    tile.dataset.lead = lead || "";
    const context = (part, text) => {
      const id = `${tile.id}-${part}`;
      if (previousId && previousId !== tile.id) tile.querySelector(`#${previousId}-${part}`)?.remove?.();
      let label = tile.querySelector(`#${id}`);
      if (!text) {
        label?.remove?.();
        return null;
      }
      if (!label) {
        label = document.createElement("span");
        label.id = id;
        label.hidden = true;
        tile.appendChild(label);
      }
      label.textContent = text;
      return id;
    };
    tile.setAttribute("aria-labelledby", [context("lead", lead), tile.id].filter(Boolean).join(" "));
    const tooltip = tile.getAttribute("aria-describedby")?.split(" ").includes("slot-tooltip");
    const description = [context("detail", detail), tooltip && "slot-tooltip"].filter(Boolean).join(" ");
    if (description) tile.setAttribute("aria-describedby", description);
    else tile.removeAttribute("aria-describedby");
  }

  function searchSummaryText(matched, total, term) {
    if (!term) {
      return "";
    }
    if (!matched) {
      return `No bays match "${term}".`;
    }
    return `${matched} of ${total} bay${total === 1 ? "" : "s"} match`;
  }

  function renderSearchSummary({ autoSelect = false } = {}) {
    const tiles = Array.from(grid.querySelectorAll(".slot-tile[data-slot]"));
    const matches = tiles.filter((tile) => !tile.classList.contains("filtered-out"));
    const term = state.search ? String(searchBox?.value || "").trim() : "";
    if (searchSummary) {
      setTextIfChanged(searchSummary, searchSummaryText(matches.length, tiles.length, term));
      searchSummary.classList.toggle("hidden", !term);
    }
    if (searchClearButton) {
      searchClearButton.classList.toggle("hidden", !term);
    }
    if (!autoSelect || !term || matches.length !== 1 || mappingEditorHasUnsavedChanges()) {
      return;
    }
    const slotNumber = Number(matches[0].dataset.slot);
    if (Number.isInteger(slotNumber) && state.selectedSlot !== slotNumber) {
      selectSlot(slotNumber);
    }
  }

  function clearSearch() {
    if (searchBox) {
      searchBox.value = "";
    }
    state.search = "";
    refreshGridFilterState();
    searchBox?.focus();
  }

  function passesFilter(slot) {
    if (!state.search) return true;
    return String(slot.search_text || "").toLowerCase().includes(state.search)
      || diskHealthView(slot, getSmartSummaryEntry(slot)?.data, state.snapshotExportMeta?.generated_at).label.toLowerCase().includes(state.search);
  }

  function gridTileMatchesFilter(tile) {
    const slotNumber = Number(tile?.dataset?.slot);
    if (!Number.isInteger(slotNumber)) {
      return !state.search;
    }
    const selectedView = getSelectedStorageViewRuntime();
    if (selectedView) {
      const storageViewSlot = storageViewRuntimeSlotByIndex(selectedView, slotNumber);
      if (!storageViewSlot) {
        return !state.search;
      }
      const liveSlot = getLiveBackedStorageViewSlot(selectedView, storageViewSlot);
      if (liveSlot) return passesFilter(liveSlot);
      return state.storageViewsOutdated ? !state.search : storageViewRuntimeMatchesFilter(storageViewSlot);
    }
    const liveSlot = getSlotById(slotNumber);
    return liveSlot ? passesFilter(liveSlot) : !state.search;
  }

  function refreshGridFilterState(options = {}) {
    grid.querySelectorAll(".slot-tile[data-slot]").forEach((tile) => {
      tile.classList.toggle("filtered-out", !gridTileMatchesFilter(tile));
    });
    renderSearchSummary(options);
  }

  function refreshGridTileAriaLabel(slotNumber, label) {
    grid.querySelectorAll(".slot-tile[data-slot]").forEach((tile) => {
      if (Number(tile.dataset.slot) === Number(slotNumber)) {
        bayName(tile, label);
      }
    });
  }

  function hideSlotTooltip() {
    if (!slotTooltipEl) {
      return;
    }
    slotTooltipEl.classList.add("hidden");
    slotTooltipEl.setAttribute("aria-hidden", "true");
    slotTooltipEl.innerHTML = "";
  }

  function positionSlotTooltip(clientX, clientY) {
    if (!slotTooltipEl || slotTooltipEl.classList.contains("hidden")) {
      return;
    }

    const margin = 14;
    const maxLeft = window.innerWidth - slotTooltipEl.offsetWidth - margin;
    const maxTop = window.innerHeight - slotTooltipEl.offsetHeight - margin;
    const left = Math.min(clientX + 18, Math.max(margin, maxLeft));
    const top = Math.min(clientY + 18, Math.max(margin, maxTop));
    slotTooltipEl.style.left = `${Math.max(margin, left)}px`;
    slotTooltipEl.style.top = `${Math.max(margin, top)}px`;
  }

  function positionSlotTooltipFromElement(element) {
    if (!element) {
      return;
    }
    const rect = element.getBoundingClientRect();
    positionSlotTooltip(rect.right, rect.top + rect.height / 2);
  }

  function refreshHoveredTooltip(anchorElement = null) {
    if (state.mappingReadback || state.hoveredSlot === null || !slotTooltipEl) {
      return;
    }
    const selectedView = getSelectedStorageViewRuntime();
    let lines = [];

    if (selectedView) {
      const storageViewSlot = getSelectedStorageViewRuntimeSlot(state.hoveredSlot);
      if (!storageViewSlot) {
        state.hoveredSlot = null;
        hideSlotTooltip();
        return;
      }
      const liveSlot = state.storageViewsOutdated ? getLiveBackedStorageViewSlot(selectedView, storageViewSlot) : null;
      if (!liveSlot && state.storageViewsOutdated) {
        hideSlotTooltip();
        return;
      }
      if (liveSlot) {
        const smartEntry = getStorageViewSmartSummaryEntry(selectedView, storageViewSlot) || getSmartSummaryEntry(liveSlot);
        lines = buildTooltipLines({ ...liveSlot, slot_label: storageViewSlot.slot_label || liveSlot.slot_label }, smartEntry, storageViewSlot.slot_index);
      } else {
        const smartEntry = getStorageViewSmartSummaryEntry(selectedView, storageViewSlot);
        lines = buildStorageViewTooltipLines(storageViewSlot, selectedView, smartEntry);
      }
    } else {
      const slot = getSlotById(state.hoveredSlot);
      if (!slot) {
        state.hoveredSlot = null;
        hideSlotTooltip();
        return;
      }
      const smartEntry = getSmartSummaryEntry(slot);
      lines = buildTooltipLines(slot, smartEntry);
    }
    const [headline, ...rest] = lines;
    slotTooltipEl.innerHTML = `
      <div class="slot-tooltip-title">${escapeHtml(headline)}</div>
      ${rest.map((line) => `<div class="slot-tooltip-line">${escapeHtml(line)}</div>`).join("")}
    `;
    slotTooltipEl.classList.remove("hidden");
    slotTooltipEl.setAttribute("aria-hidden", "false");
    if (anchorElement) {
      positionSlotTooltipFromElement(anchorElement);
    }
  }

  function hasStoragePeerGroup(slot) {
    return Boolean(slot && slot.pool_name && (slot.vdev_name || slot.vdev_class === "spare"));
  }

  function sameStoragePeerGroup(left, right) {
    if (!left || !right || !left.pool_name || !right.pool_name) {
      return false;
    }
    if (left.pool_name !== right.pool_name || left.vdev_class !== right.vdev_class) {
      return false;
    }
    if (left.vdev_class === "spare") {
      return Boolean(left.device_name && right.device_name);
    }
    return Boolean(left.vdev_name && right.vdev_name && left.vdev_name === right.vdev_name);
  }

  function getSelectedPeerContext() {
    const selectedStorageView = getSelectedStorageViewRuntime();
    if (selectedStorageView) {
      if (!isLiveStyledStorageView(selectedStorageView)) {
        return { active: false, peerSlots: new Set() };
      }
      const selectedStorageViewSlot = getSelectedStorageViewRuntimeSlot(state.selectedSlot);
      const selectedLiveSlot = getLiveBackedStorageViewSlot(selectedStorageView, selectedStorageViewSlot);
      if (!hasStoragePeerGroup(selectedLiveSlot)) {
        return { active: false, peerSlots: new Set() };
      }

      const peerSlots = new Set(
        (selectedStorageView.slots || [])
          .filter((candidate) => {
            const candidateLiveSlot = getLiveBackedStorageViewSlot(selectedStorageView, candidate);
            return Boolean(
              candidateLiveSlot &&
              sameStoragePeerGroup(candidateLiveSlot, selectedLiveSlot) &&
              candidateLiveSlot.device_name
            );
          })
          .map((candidate) => candidate.slot_index)
      );

      return {
        active: peerSlots.size > 1,
        peerSlots,
      };
    }
    const slot = getSlotById(state.selectedSlot);
    if (!hasStoragePeerGroup(slot)) {
      return { active: false, peerSlots: new Set() };
    }

    const peerSlots = new Set(
      state.snapshot.slots
        .filter((candidate) =>
          sameStoragePeerGroup(candidate, slot) &&
          candidate.device_name
        )
        .map((candidate) => candidate.slot)
    );

    return {
      active: peerSlots.size > 1,
      peerSlots,
    };
  }

  function focusedGridSlotKey() {
    const activeElement = document.activeElement;
    if (!activeElement || !grid.contains(activeElement)) {
      return null;
    }
    return activeElement.closest?.(".slot-tile[data-slot]")?.dataset?.slot || null;
  }

  function visibleGridTiles() {
    return Array.from(grid.querySelectorAll(".slot-tile[data-slot]"))
      .filter((tile) => !tile.classList.contains("filtered-out") && !tile.disabled);
  }

  function restoreGridFocus(slotKey) {
    if (slotKey === null || slotKey === undefined) {
      return;
    }
    const matchingTile = Array.from(grid.querySelectorAll(".slot-tile[data-slot]"))
      .find((tile) => tile.dataset.slot === String(slotKey) && !tile.classList.contains("filtered-out") && !tile.disabled);
    const fallbackTile = visibleGridTiles()[0] || null;
    const recoveryTarget = searchBox?.isConnected && !searchBox.disabled ? searchBox : null;
    (matchingTile || fallbackTile || recoveryTarget)?.focus({ preventScroll: true });
  }

  function fabricSlotNumberForGridTile(tile, selectedStorageView = getSelectedStorageViewRuntime()) {
    const renderedSlotNumber = Number(tile?.dataset?.slot);
    if (!Number.isInteger(renderedSlotNumber)) {
      return null;
    }
    if (!selectedStorageView) {
      return renderedSlotNumber;
    }
    const storageViewSlot = storageViewRuntimeSlotByIndex(selectedStorageView, renderedSlotNumber);
    const liveSlot = getLiveBackedStorageViewSlot(selectedStorageView, storageViewSlot);
    return Number.isInteger(liveSlot?.slot) ? liveSlot.slot : null;
  }

  function refreshGridSelectionState({ scrollSelected = false } = {}) {
    const peerContext = getSelectedPeerContext();
    const fabricSlots = sasFabricSelectedSlotSet();
    const selectedStorageView = getSelectedStorageViewRuntime();
    let selectedTile = null;
    grid.querySelectorAll(".slot-tile[data-slot]").forEach((tile) => {
      const slotNumber = Number(tile.dataset.slot);
      const selected = state.selectedSlot === slotNumber;
      if (selected) selectedTile = tile;
      tile.classList.toggle("selected", selected);
      tile.setAttribute("aria-pressed", selected ? "true" : "false");

      const peerHighlighted = !selected && peerContext.active && peerContext.peerSlots.has(slotNumber);
      tile.classList.toggle("peer-highlight", peerHighlighted);
      tile.classList.toggle("peer-dimmed", !selected && peerContext.active && !peerHighlighted);

      const fabricSlotNumber = fabricSlotNumberForGridTile(tile, selectedStorageView);
      const fabricContextActive = fabricSlots.size > 0 && Number.isInteger(fabricSlotNumber);
      const fabricHighlighted = fabricContextActive && fabricSlots.has(fabricSlotNumber);
      tile.classList.toggle("fabric-highlight", fabricHighlighted);
      tile.classList.toggle("fabric-dimmed", fabricContextActive && !fabricHighlighted);
      if (fabricHighlighted) {
        tile.classList.remove("peer-dimmed");
      }
    });
    if (scrollSelected && selectedTile) scrollTileIntoShell(chassisShell, selectedTile);
    // Ring tiles change with the selection, and so does the set of chips to place.
    scheduleStateChipPlacement();
  }

  // Every tile kind uses the grid delegated handlers; tiles carry no
  // listeners, so a re-render attaches nothing per bay.
  function delegatedGridSlot(tile) {
    const slotNumber = Number(tile?.dataset?.slot);
    if (!Number.isInteger(slotNumber)) {
      return null;
    }
    const view = getSelectedStorageViewRuntime();
    if (view) {
      const viewSlot = storageViewRuntimeSlotByIndex(view, slotNumber) || {
        slot_index: slotNumber,
        slot_label: `Slot ${slotNumber + 1}`,
        occupied: false,
        presence_known: false,
        state: "unknown",
      };
      return { key: slotNumber, view, viewSlot, liveSlot: null };
    }
    const liveSlot = getSlotById(slotNumber) || {
      slot: slotNumber,
      slot_label: formatSlotLabel(slotNumber),
      state: "unknown",
    };
    return { key: slotNumber, view: null, viewSlot: null, liveSlot };
  }

  function delegatedGridTile(event) {
    const tile = event.target?.closest?.(".slot-tile[data-slot]") || null;
    return tile && grid.contains(tile) ? tile : null;
  }

  function requestDelegatedSlotSmartSummary(target) {
    if (target.view) {
      const liveSlot = target.view.kind === "ses_enclosure" ? getLiveBackedStorageViewSlot(target.view, target.viewSlot) : null;
      if (state.storageViewsOutdated) {
        return liveSlot ? ensureSmartSummaryOnInteraction(liveSlot) : Promise.resolve();
      }
      if (liveSlot && !getStorageViewSmartCacheKey(target.view, target.viewSlot)) {
        return ensureSmartSummaryOnInteraction(liveSlot);
      }
      return ensureStorageViewSmartSummary(target.view, target.viewSlot);
    }
    return ensureSmartSummaryOnInteraction(target.liveSlot);
  }

  function endDelegatedTileHover(tile) {
    if (state.hoveredSlot === Number(tile.dataset.slot)) {
      state.hoveredSlot = null;
    }
    hideSlotTooltip();
  }

  function bindDelegatedGridInteractions() {
    grid.addEventListener("mouseover", (event) => {
      const tile = delegatedGridTile(event);
      const target = tile ? delegatedGridSlot(tile) : null;
      if (!target || tile.contains(event.relatedTarget)) {
        return;
      }
      state.hoveredSlot = target.key;
      refreshHoveredTooltip(tile);
      positionSlotTooltip(event.clientX, event.clientY);
      void requestDelegatedSlotSmartSummary(target);
    });
    let tooltipMoveFrameId = null;
    let pendingTooltipX = 0;
    let pendingTooltipY = 0;
    grid.addEventListener("mousemove", (event) => {
      const tile = delegatedGridTile(event);
      if (tile && state.hoveredSlot === Number(tile.dataset.slot)) {
        pendingTooltipX = event.clientX;
        pendingTooltipY = event.clientY;
        if (typeof window.requestAnimationFrame === "function") {
          if (tooltipMoveFrameId === null) {
            tooltipMoveFrameId = window.requestAnimationFrame(() => {
              tooltipMoveFrameId = null;
              if (state.hoveredSlot !== null) {
                positionSlotTooltip(pendingTooltipX, pendingTooltipY);
              }
            });
          }
        } else {
          positionSlotTooltip(pendingTooltipX, pendingTooltipY);
        }
      }
    });
    grid.addEventListener("mouseout", (event) => {
      const tile = delegatedGridTile(event);
      if (!tile || tile.contains(event.relatedTarget)) {
        return;
      }
      if (tooltipMoveFrameId !== null && typeof window.cancelAnimationFrame === "function") {
        window.cancelAnimationFrame(tooltipMoveFrameId);
        tooltipMoveFrameId = null;
      }
      endDelegatedTileHover(tile);
    });
    grid.addEventListener("focusin", (event) => {
      const tile = delegatedGridTile(event);
      const target = tile ? delegatedGridSlot(tile) : null;
      if (!target) {
        return;
      }
      state.hoveredSlot = target.key;
      refreshHoveredTooltip(tile);
      positionSlotTooltipFromElement(tile);
      void requestDelegatedSlotSmartSummary(target);
    });
    grid.addEventListener("focusout", (event) => {
      const tile = delegatedGridTile(event);
      if (!tile || tile.contains(event.relatedTarget)) {
        return;
      }
      endDelegatedTileHover(tile);
    });
    grid.addEventListener("click", (event) => {
      const tile = delegatedGridTile(event);
      const target = tile ? delegatedGridSlot(tile) : null;
      if (!target) {
        return;
      }
      if (state.selectedSlot === target.key) {
        clearSelectedSlot();
      } else {
        selectSlot(target.key);
      }
    });
  }

  function gridSlotPosition(slotNumber) {
    const rows = activeLayoutRows();
    for (let rowIndex = 0; rowIndex < rows.length; rowIndex += 1) {
      const columnIndex = (rows[rowIndex] || []).indexOf(slotNumber);
      if (columnIndex >= 0) {
        return { rowIndex, columnIndex, rows };
      }
    }
    return null;
  }

  // Up and Down move to the nearest visible bay in the row above or below,
  // so a four-row shelf is walked like the physical chassis.
  function adjacentRowTile(tile, step) {
    const position = gridSlotPosition(Number(tile.dataset.slot));
    if (!position) {
      return null;
    }
    const visibleBySlot = new Map(visibleGridTiles().map((candidate) => [Number(candidate.dataset.slot), candidate]));
    for (let rowIndex = position.rowIndex + step; rowIndex >= 0 && rowIndex < position.rows.length; rowIndex += step) {
      let nearest = null;
      let nearestDistance = Infinity;
      (position.rows[rowIndex] || []).forEach((slotNumber, columnIndex) => {
        const candidate = visibleBySlot.get(slotNumber);
        const distance = Math.abs(columnIndex - position.columnIndex);
        if (candidate && distance < nearestDistance) {
          nearest = candidate;
          nearestDistance = distance;
        }
      });
      if (nearest) {
        return nearest;
      }
    }
    return null;
  }

  function nextGridTileForKey(tile, key) {
    const vertical = key === "ArrowUp" || key === "ArrowDown";
    if (vertical && gridSlotPosition(Number(tile.dataset.slot))) {
      return adjacentRowTile(tile, key === "ArrowUp" ? -1 : 1);
    }
    const tiles = visibleGridTiles();
    const currentIndex = tiles.indexOf(tile);
    if (currentIndex < 0) {
      return null;
    }
    const delta = key === "ArrowLeft" || key === "ArrowUp" ? -1 : 1;
    return tiles[currentIndex + delta] || null;
  }

  function bindDelegatedGridKeyboardNavigation() {
    grid.addEventListener("keydown", (event) => {
      const tile = delegatedGridTile(event);
      if (!tile || !["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) {
        return;
      }
      const nextTile = nextGridTileForKey(tile, event.key);
      if (!nextTile) {
        return;
      }
      event.preventDefault();
      scrollTileIntoShell(chassisShell, nextTile);
      nextTile.focus({ preventScroll: true });
    });
  }

  // Pairs live and fresh tiles when rows, groups, dividers and slot order
  // match; any other difference returns false (layout changed).
  function matchGridStructure(current, next, pairs) {
    if (current.childElementCount !== next.childElementCount) {
      return false;
    }
    let currentChild = current.firstElementChild;
    let nextChild = next.firstElementChild;
    while (currentChild) {
      const currentIsTile = currentChild.matches(".slot-tile[data-slot]");
      if (currentIsTile !== nextChild.matches(".slot-tile[data-slot]")) {
        return false;
      }
      if (currentIsTile) {
        if (currentChild.dataset.slot !== nextChild.dataset.slot) {
          return false;
        }
        pairs.push([currentChild, nextChild]);
      } else if (!currentChild.childElementCount && !nextChild.childElementCount) {
        if (!currentChild.isEqualNode(nextChild)) {
          return false;
        }
      } else if (
        currentChild.tagName !== nextChild.tagName
        || currentChild.className !== nextChild.className
        || currentChild.getAttribute("style") !== nextChild.getAttribute("style")
        || !matchGridStructure(currentChild, nextChild, pairs)
      ) {
        return false;
      }
      currentChild = currentChild.nextElementSibling;
      nextChild = nextChild.nextElementSibling;
    }
    return true;
  }

  function syncElementAttributes(current, next) {
    Array.from(current.attributes).forEach((attribute) => {
      if (!next.hasAttribute(attribute.name)) {
        current.removeAttribute(attribute.name);
      }
    });
    Array.from(next.attributes).forEach((attribute) => {
      if (current.getAttribute(attribute.name) !== attribute.value) {
        current.setAttribute(attribute.name, attribute.value);
      }
    });
  }

  function tileChildrenEqual(current, next) {
    const currentNodes = current.childNodes;
    const nextNodes = next.childNodes;
    if (currentNodes.length !== nextNodes.length) {
      return false;
    }
    for (let index = 0; index < currentNodes.length; index += 1) {
      if (!currentNodes[index].isEqualNode(nextNodes[index])) {
        return false;
      }
    }
    return true;
  }

  let stateChipFrameId = null;
  const STATE_CHIP_OBSTACLES = [
    ".slot-status-led, .slot-latch, .slot-number, .slot-device, .slot-pool, .slot-tertiary, .slot-heatmap-value",
    ...["hole", "latch", "head > *", "device", "summary", "tertiary", "label-plate", "boot-chip", "boot-connector"]
      .map((part) => `.storage-view-runtime-card-${part}`),
  ].join(", ");

  // #1145: a heat value never wraps. One that does not fit its bay steps
  // down until it does: a smaller font, then (in a tall bay) turned to run
  // along it, then without its unit, and last with the bay's lines closed
  // up around it and a size's unit joined to it. The device and serial lines
  // stay; the title keeps the whole value. A face takes one step for all its
  // bays of a shape, the first at which every value fits, so they read alike
  // and the state chip has one badge shape to clear.
  function fitHeatmapBadges(tileMetricsCache = new Map()) {
    const badges = Array.from(grid.querySelectorAll(".slot-tile > .slot-number ~ .slot-heatmap-value"));
    if (!badges.length) {
      return;
    }
    const readTileMetrics = (tile) => {
      const key = `${tile.className || ""}|${tile.style?.borderWidth || ""}|${tile.style?.padding || ""}`;
      let metrics = tileMetricsCache.get(key);
      if (!metrics) {
        const pad = getComputedStyle(tile);
        const inset = (side) => parseFloat(pad[`border-${side}-width`]) + parseFloat(pad[`padding-${side}`]) - 3;
        metrics = {
          left: inset("left"),
          top: inset("top"),
          right: inset("right"),
          bottom: inset("bottom"),
          borderRight: parseFloat(pad.borderRightWidth),
          borderBottom: parseFloat(pad.borderBottomWidth),
        };
        tileMetricsCache.set(key, metrics);
      }
      return metrics;
    };
    // Write phase 0: reset badges to full values before any layout reads.
    badges.forEach((badge) => {
      const value = badge.dataset.value ??= badge.textContent;
      if (badge.textContent !== value) {
        badge.textContent = value;
      }
      if ("fit" in badge.dataset) {
        delete badge.dataset.fit;
      }
    });
    // Read phase 0: classify visible badges, cache shape insets and label elements.
    const groups = { tall: [], short: [] };
    badges.forEach((badge) => {
      if (!badge.clientWidth) {
        return;
      }
      const tile = badge.parentElement;
      const tileWidth = tile.clientWidth;
      const shape = tile.clientHeight > tileWidth * 1.5 ? "tall" : "short";
      const rect = tile.getBoundingClientRect();
      const insets = readTileMetrics(tile);
      const lines = Array.from(tile.querySelectorAll(":scope > :is(.slot-device, .slot-pool, .slot-tertiary)"));
      const value = badge.dataset.value;
      const compact = /\d [KMGTPE]?B\b/.test(value) ? value.replace(/\/\w+$/, "") : value.split(" ")[0];
      groups[shape].push({
        badge,
        tile,
        height: rect.height,
        width: tileWidth,
        insets,
        lines,
        value,
        compact,
        tight: compact.replace(" ", ""),
      });
    });
    // The bay keeps its height; the badge and the labels stay in its content
    // box (the padding holds the latch, LED and chip), the labels at full
    // height.
    const lineVisible = (line) => {
      if (typeof line.checkVisibility === "function") return line.checkVisibility({ visibilityProperty: true });
      const style = typeof getComputedStyle === "function" ? getComputedStyle(line) : null;
      return !(style?.display === "none" || style?.visibility === "hidden" || style?.visibility === "collapse");
    };
    const within = (box, area) => box.left >= area.left - 1 && box.top >= area.top - 1
      && box.right <= area.right + 1 && box.bottom <= area.bottom + 1;
    const fits = (member) => {
      const { badge, tile, height, insets, lines } = member;
      if (badge.scrollWidth > badge.clientWidth + 1 || badge.scrollHeight > badge.clientHeight + 1) {
        return false;
      }
      const bay = tile.getBoundingClientRect();
      if (Math.abs(bay.height - height) >= 1) {
        return false;
      }
      const content = {
        left: bay.left + insets.left,
        top: bay.top + insets.top,
        right: bay.right - insets.right,
        bottom: bay.bottom - insets.bottom,
      };
      if (!within(badge.getBoundingClientRect(), content)) {
        return false;
      }
      for (const line of lines) {
        if (!lineVisible(line)) {
          continue;
        }
        if (line.scrollHeight > line.clientHeight + 1 || !within(line.getBoundingClientRect(), content)) {
          return false;
        }
      }
      return true;
    };
    const steps = {
      tall: ["small", "vertical", "vertical small", "compact small", "compact vertical small", "compact vertical small tight"],
      short: ["small", "compact small"],
    };
    // Check worst-case members first (longest label, narrowest bay) and batch
    // reads across all active shape groups before applying the next write step.
    let active = Object.entries(groups)
      .filter(([, members]) => members.length > 0)
      .map(([shape, members]) => {
        const ordered = [...members].sort((a, b) => (b.value.length - a.value.length) || (a.width - b.width));
        return { shape, members, ordered, step: 0, blocker: ordered[0] };
      });
    while (active.length) {
      const pendingWrites = [];
      const nextActive = [];
      for (const group of active) {
        let failed = null;
        if (group.blocker && !fits(group.blocker)) {
          failed = group.blocker;
        } else {
          for (const member of group.ordered) {
            if (member !== group.blocker && !fits(member)) {
              failed = member;
              break;
            }
          }
        }
        if (failed) {
          group.blocker = failed;
          pendingWrites.push(group);
        }
      }
      for (const group of pendingWrites) {
        const fit = steps[group.shape][group.step];
        const isCompact = fit.startsWith("compact");
        const isTight = fit.endsWith("tight");
        for (const member of group.members) {
          member.badge.dataset.fit = fit;
          const nextText = !isCompact ? member.value : isTight ? member.tight : member.compact;
          if (member.badge.textContent !== nextText) {
            member.badge.textContent = nextText;
          }
        }
        group.step += 1;
        if (group.step < steps[group.shape].length) {
          nextActive.push(group);
        }
      }
      active = nextActive;
    }
  }

  function clearSlotNumberFromLed() {
    // Only labels of four or more characters. A lowered number leaves less room for the state sign,
    // so a faulty or blinking bay and the heat map keep their place for it.
    const tiles = [];
    grid.querySelectorAll(".slot-tile[data-slot]").forEach((tile) => {
      const num = tile.querySelector(":scope > .slot-number");
      const led = tile.querySelector(":scope > .slot-status-led");
      if (num && led && num.textContent.trim().length > 3
        && !["state-fault", "state-identify", "heatmap-active", "heatmap-missing"].some((name) => tile.classList.contains(name))) {
        tiles.push([tile, num, led]);
      } else tile.classList.remove("slot-number-below-led");
    });
    // A bay that still looks the same keeps its last answer. Measuring all of them took most of a refresh on a large shelf.
    const look = ([tile, num]) => [window.innerWidth, chassisShell.dataset.faceStyle, tile.className,
      tile.clientWidth, tile.clientHeight, num.clientWidth, num.textContent].join("|");
    const changed = tiles.filter((entry) => entry[0].measuredLook !== look(entry));
    changed.forEach(([tile]) => tile.classList.remove("slot-number-below-led"));
    const colliding = [];
    changed.forEach(([tile, num, led]) => {
      if (!num.clientWidth || !led.clientWidth) {
        return;
      }
      const nr = num.getBoundingClientRect();
      const lr = led.getBoundingClientRect();
      if (nr.right > lr.left - 2 && nr.left < lr.right + 2 && nr.top < lr.bottom + 2 && nr.bottom > lr.top - 2) {
        colliding.push(tile);
      }
    });
    colliding.forEach((tile) => tile.classList.add("slot-number-below-led"));
    changed.forEach((entry) => { entry[0].measuredLook = look(entry); });
  }

  function placeStateChips() {
    stateChipFrameId = null;
    if (!chassisShell) {
      return;
    }
    if (typeof clearSlotNumberFromLed === "function") {
      clearSlotNumberFromLed();
    }
    const tileMetricsCache = new Map();
    fitHeatmapBadges(tileMetricsCache);
    const bays = [];
    const tiles = [];
    const tileBorderCache = new Map();
    const partVisibilityCache = new Map();
    // #925: every bay draws its chip, ringed ones included (the ring is an
    // outline on the tile), so every bay steers the spot.
    grid.querySelectorAll(".slot-tile[data-slot]").forEach((tile) => {
      if (!tile.clientWidth) {
        return;
      }
      const box = tile.getBoundingClientRect();
      const left = box.left + tile.clientLeft;
      const top = box.top + tile.clientTop;
      const tileClass = tile.className || "";
      const parts = [];
      tile.querySelectorAll(STATE_CHIP_OBSTACLES).forEach((part) => {
        const rect = part.getBoundingClientRect();
        if (!rect.width || !rect.height) {
          return;
        }
        let visible;
        const inlineVisibility = part.style?.visibility;
        if (inlineVisibility) {
          visible = inlineVisibility !== "hidden";
        } else {
          const visKey = `${tileClass}|${part.className || ""}`;
          visible = partVisibilityCache.get(visKey);
          if (visible === undefined) {
            visible = getComputedStyle(part).visibility !== "hidden";
            partVisibilityCache.set(visKey, visible);
          }
        }
        if (visible) {
          parts.push({ left: rect.left - left, top: rect.top - top, right: rect.right - left, bottom: rect.bottom - top });
        }
      });
      const borderKey = `${tileClass}|${tile.style?.borderWidth || ""}`;
      let borders = tileBorderCache.get(borderKey);
      if (!borders) {
        const cached = tileMetricsCache.get(`${tileClass}|${tile.style?.borderWidth || ""}|${tile.style?.padding || ""}`);
        if (cached) {
          borders = { right: cached.borderRight, bottom: cached.borderBottom };
        } else {
          const style = getComputedStyle(tile);
          borders = { right: parseFloat(style.borderRightWidth), bottom: parseFloat(style.borderBottomWidth) };
        }
        tileBorderCache.set(borderKey, borders);
      }
      bays.push({ width: box.right - left - borders.right, height: box.bottom - top - borders.bottom, parts });
      tiles.push(tile);
    });
    slotScrollHint?.classList.toggle("is-visible", bays.length > 0 && chassisShell.scrollWidth > chassisShell.clientWidth + 1);
    if (!bays.length) {
      delete chassisShell.dataset.chipSpot;
      delete chassisShell.dataset.chipSize;
      return;
    }
    const apply = (element, choice) => {
      element.style.setProperty("--chip-right", `${choice.right}px`);
      element.style.setProperty("--chip-top", `${choice.top}px`);
      element.style.setProperty("--chip-size", `${choice.size}px`);
      element.dataset.chipSize = choice.size;
    };
    const choice = chooseStateChipSpot(bays);
    const perBayChoices = choice ? null : bays.map((bay) => chooseStateChipSpot([bay], 24, 6, true));
    // Write phase: apply all DOM mutations after reads and placement math finish.
    tiles.forEach((tile) => {
      if ("chipSize" in tile.dataset) delete tile.dataset.chipSize;
      if ("chipHidden" in tile.dataset) delete tile.dataset.chipHidden;
      if (tile.style.getPropertyValue("--chip-right")) tile.style.removeProperty("--chip-right");
      if (tile.style.getPropertyValue("--chip-top")) tile.style.removeProperty("--chip-top");
      if (tile.style.getPropertyValue("--chip-size")) tile.style.removeProperty("--chip-size");
    });
    chassisShell.dataset.chipSpot = choice?.spot || "free";
    if (choice) {
      apply(chassisShell, choice);
    } else {
      delete chassisShell.dataset.chipSize;
      perBayChoices.forEach((own, index) => {
        // Scan per bay, full size first. All results use the free-spot offsets.
        if (own) apply(tiles[index], own);
        else tiles[index].dataset.chipHidden = "true";
      });
    }
  }

  function scheduleStateChipPlacement() {
    if (stateChipFrameId === null) {
      stateChipFrameId = requestAnimationFrame(placeStateChips);
    }
  }

  // #461: renders build into a detached container. An unchanged layout patches
  // existing tiles in place (no new tiles; focus and hover stay); a new layout
  // replaces the grid.
  function commitGridRender(staging) {
    const pairs = [];
    if (!grid.childElementCount || !matchGridStructure(grid, staging, pairs)) {
      grid.replaceChildren(...staging.childNodes);
      return "replaced";
    }
    let patched = 0;
    pairs.forEach(([tile, next]) => {
      // Measured after the render, see clearSlotNumberFromLed.
      if (tile.classList.contains("slot-number-below-led")) next.classList.add("slot-number-below-led");
      if (tile.isEqualNode(next)) {
        return;
      }
      patched += 1;
      syncElementAttributes(tile, next);
      if (!tileChildrenEqual(tile, next)) {
        tile.replaceChildren(...next.childNodes);
      }
    });
    return patched ? "patched" : "unchanged";
  }

  // Renders hide the tooltip; a hovered or focused tile that survives the
  // commit gets no new mouseover/focusin, so redraw its tooltip here.
  function restoreReusedTileTooltip(outcome) {
    if (outcome === "replaced" || !Number.isInteger(state.hoveredSlot)) {
      return;
    }
    const tile = Array.from(grid.querySelectorAll(".slot-tile[data-slot]"))
      .find((candidate) => Number(candidate.dataset.slot) === state.hoveredSlot);
    if (tile && (tile.matches(":hover") || tile === document.activeElement)) {
      refreshHoveredTooltip(tile);
    }
  }

  function showBayHealth(slot, health) {
    const tone = slot.state === "identify" ? "identify" : health.state;
    detailStatePill.textContent = tone === "identify" ? stateLabel(slot) : health.badge || (tone === "unknown" && health.label) || stateLabel(slot);
    detailStatePill.className = `state-pill state-${tone === "matched" ? "healthy" : tone}`;
  }

  // A suspended laptop may resume with its monotonic timer still paused.
  const recheckHealth = () => { if (state.healthTimer && !document.hidden) repaintAgedHealth(); };
  window.addEventListener("focus", recheckHealth);
  document.addEventListener("visibilitychange", recheckHealth);

  // Repaint only health, never initiate a read or write back to the inventory.
  function paintSmartBays() {
    const view = getSelectedStorageViewRuntime();
    let expiry = Infinity;
    state.reportedHealth = new Set();
    grid.querySelectorAll(".slot-tile[data-slot]").forEach((tile) => {
      const index = Number(tile.dataset.slot);
      const saved = view && storageViewRuntimeSlotByIndex(view, index);
      const live = view ? saved && getLiveBackedStorageViewSlot(view, saved) : getSlotById(index);
      const slot = live || saved;
      if (!slot || (!live && state.storageViewsOutdated) || slotOccupancy(slot) !== "present") return;
      const entry = (saved && getStorageViewSmartSummaryEntry(view, saved)) || (live && getSmartSummaryEntry(live));
      const health = diskHealthView(slot, entry?.data, state.snapshotExportMeta?.generated_at);
      if (health.badge) state.reportedHealth.add(index);
      if (health.expires) expiry = Math.min(expiry, health.expires);
      if (slot.state !== "identify") {
        for (const key of ["fault", "healthy", "unknown"]) {
          tile.classList.toggle(`state-${key}`, key === health.state || (key === "healthy" && health.state === "matched"));
        }
      }
      if (health.badge) tile.dataset.smart = health.badge;
      else delete tile.dataset.smart;
      tile.title = health.at ? `${health.label} · ${formatTimestamp(health.at)}` : "";
      if (health.at && state.selectedSlot === index) showBayHealth(slot, health);
      if (state.search) tile.classList.toggle("filtered-out", !gridTileMatchesFilter(tile));
    });
    window.clearTimeout(state.healthTimer);
    state.healthTimer = !state.snapshotMode && Number.isFinite(expiry) ? window.setTimeout(repaintAgedHealth, expiry + 1) : null;
  }

  // The Attention Score counts an unknown health, so it ages with the reading.
  function repaintAgedHealth() {
    paintSmartBays();
    renderSummary();
    if (state.search) renderSearchSummary();
    if (state.heatmap.enabled) refreshHeatmapTileOverlays();
  }

  function renderGrid() {
    const focusedSlotKeyBeforeRender = focusedGridSlotKey();
    const staging = document.createElement("div");
    const finishGridRender = () => {
      const outcome = commitGridRender(staging);
      paintSmartBays();
      refreshGridSelectionState();
      renderSearchSummary();
      restoreGridFocus(focusedSlotKeyBeforeRender);
      restoreReusedTileTooltip(outcome);
    };
    const selectedStorageView = getSelectedStorageViewRuntime();
    if (selectedStorageView) {
      renderStorageViewGrid(selectedStorageView, staging);
      finishGridRender();
      return;
    }
    const selectedProfile = getSelectedProfile();
    if (selectedProfile?.face_style === "nvme-carrier") {
      renderLiveNvmeCarrierGrid(selectedProfile, staging);
      finishGridRender();
      return;
    }
    hideSlotTooltip();
    const slotsByNumber = new Map(state.snapshot.slots.map((slot) => [slot.slot, slot]));
    const sharedMount = sharedMountPoolName(state.snapshot.slots, currentPlatform());
    const peerContext = getSelectedPeerContext();
    const layoutRows = activeLayoutRows();
    const geometry = buildChassisGeometry(buildViewProfile(), layoutRows);
    const heatmapContext = buildHeatmapContext();
    const fabricSlots = sasFabricSelectedSlotSet();
    renderHeatmapControls(heatmapContext);
    const appendTile = (container, slotNumber, tileIndex = null, breakpoints = []) => {
      if (!Number.isInteger(slotNumber)) {
        const gapTile = document.createElement("div");
        gapTile.className = "slot-gap";
        if (tileIndex !== null && breakpoints.includes(tileIndex + 1)) {
          gapTile.classList.add("group-divider-after");
        }
        gapTile.setAttribute("aria-hidden", "true");
        container.appendChild(gapTile);
        return;
      }
      const slot = slotsByNumber.get(slotNumber) || {
        slot: slotNumber,
        slot_label: formatSlotLabel(slotNumber),
        state: "unknown",
      };
      const tile = document.createElement("button");
      tile.type = "button";
      tile.className = `slot-tile state-${slot.state}`;
      if (!passesFilter(slot)) {
        tile.classList.add("filtered-out");
      }
      if (state.selectedSlot === slot.slot) {
        tile.classList.add("selected");
      } else if (peerContext.active && peerContext.peerSlots.has(slot.slot)) {
        tile.classList.add("peer-highlight");
      } else if (peerContext.active) {
        tile.classList.add("peer-dimmed");
      }
      if (fabricSlots.size) {
        if (fabricSlots.has(slot.slot)) {
          tile.classList.add("fabric-highlight");
          tile.classList.remove("peer-dimmed");
        } else {
          tile.classList.add("fabric-dimmed");
        }
      }
      if (tileIndex !== null && breakpoints.includes(tileIndex + 1)) {
        tile.classList.add("group-divider-after");
      }
      tile.dataset.slot = String(slot.slot);
      tile.setAttribute("aria-describedby", "slot-tooltip");
      tile.setAttribute("aria-pressed", state.selectedSlot === slot.slot ? "true" : "false");
      tile.innerHTML = buildLiveSlotTileMarkup(slot, sharedMount);
      applyHeatmapToTile(tile, heatmapContext, slot.slot);
      bayName(tile, slotAccessibleName(slot), slotNameLead(slot));
      container.appendChild(tile);
    };

    renderChassisRows(layoutRows, geometry, appendTile, staging);
    finishGridRender();
  }

  function kvRow(label, value, copyable = false, title = "") {
    const hasValue = value !== null && value !== undefined && value !== "";
    const safeValue = escapeHtml(hasValue ? String(value) : "n/a");
    const encodedValue = hasValue ? encodeURIComponent(String(value)) : "";
    const titleAttribute = title ? ` title="${escapeHtml(title)}"` : "";
    // Text standing in for a value (an identifier that was not read, or one
    // still loading) is shown, but there is nothing to copy.
    const hasCopyValue = hasValue && value !== "not read" && value !== "Loading...";
    return `
      <div class="kv-row">
        <div class="kv-label">${escapeHtml(label)}</div>
        <div class="kv-value"${titleAttribute}>${safeValue}</div>
        <div>${copyable && hasCopyValue ? `<button class="copy-button" data-copy="${encodedValue}">Copy</button>` : ""}</div>
      </div>
    `;
  }

  function kvRowIfMeaningful(label, value, copyable = false, title = "") {
    if (value === null || value === undefined || value === "" || value === "n/a") {
      return "";
    }
    return kvRow(label, value, copyable, title);
  }

  function isEmptyBay(slot) {
    return slot?.state === "empty" && !slot.device_name && !slot.serial;
  }

  // SMART counters and transport facts stay one click away so the panel
  // leads with the disk, its pool and its health.
  function smartDetailsDisclosure(rows) {
    const content = rows.filter(Boolean).join("");
    if (!content) {
      return "";
    }
    return `
      <details class="detail-smart-details"${state.detailSmartExpanded ? " open" : ""}>
        <summary>SMART details</summary>
        <div class="kv-grid">${content}</div>
      </details>
    `;
  }

  async function copyTextToClipboard(text) {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(text);
      return;
    }

    if (!document.body || typeof document.execCommand !== "function") {
      throw new Error("Clipboard API unavailable");
    }

    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.left = "-1000px";
    textarea.style.top = "-1000px";
    document.body.appendChild(textarea);
    textarea.focus();
    textarea.select();

    try {
      const copied = document.execCommand("copy");
      if (!copied) {
        throw new Error("Clipboard API unavailable");
      }
    } finally {
      textarea.remove();
    }
  }

  function wireCopyButtons(root) {
    if (!root) {
      return;
    }
    root.querySelectorAll("[data-copy]").forEach((button) => {
      button.addEventListener("click", async () => {
        try {
          await copyTextToClipboard(decodeURIComponent(button.dataset.copy));
          if (statusText.textContent.startsWith("Copy failed:")) setStatus("", "info", false); // This try worked.
          setNotice("Copied to clipboard.");
        } catch (error) {
          setStatus(`Copy failed: ${error}`, "error");
        }
      });
    });
  }

  function wireDetailCopyButtons() {
    wireCopyButtons(detailKvGrid);
  }

  function escapeHtml(value) {
    return String(value)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  function operatorContext(slot) {
    return slot?.operator_context || {};
  }

  function formatVisibleOnValue(slot) {
    const labels = operatorContext(slot).visible_on_labels;
    return Array.isArray(labels) && labels.length ? labels.join(", ") : "n/a";
  }

  function formatQuantastorContextValue(slot, key) {
    const value = operatorContext(slot)[key];
    if (Array.isArray(value)) {
      return value.length ? value.join(", ") : "n/a";
    }
    return value ?? "n/a";
  }

  function isHistoryAvailable() {
    return state.history.configured && state.history.available;
  }

  function currentHistoryWindowHours() {
    return state.history.timeframeHours;
  }

  function currentHistoryReferenceTimestampMs() {
    if (state.snapshotMode && state.snapshotExportMeta?.generated_at) {
      const timestamp = new Date(state.snapshotExportMeta.generated_at).getTime();
      if (Number.isFinite(timestamp)) {
        return timestamp;
      }
    }
    return Date.now();
  }

  function formatArtifactSize(sizeBytes) {
    const numericSize = Number(sizeBytes);
    if (!(numericSize >= 0)) {
      return "n/a";
    }
    if (numericSize < 1024) {
      return `${numericSize} B`;
    }
    const kib = numericSize / 1024;
    if (kib < 1024) {
      return `${kib.toFixed(1)} KiB`;
    }
    const mib = kib / 1024;
    if (mib < 1024) {
      return `${mib.toFixed(1)} MiB`;
    }
    return `${(mib / 1024).toFixed(1)} GiB`;
  }

  function loadStoredJson(storageKey) {
    try {
      const rawValue = window.localStorage.getItem(storageKey);
      return rawValue ? JSON.parse(rawValue) : null;
    } catch (error) {
      return null;
    }
  }

  function storeJson(storageKey, payload) {
    if (state.snapshotMode) {
      return;
    }
    try {
      window.localStorage.setItem(storageKey, JSON.stringify(payload));
    } catch (error) {
      // Ignore storage write failures and keep the UI functional.
    }
  }

  function normalizePersistedPackaging(value) {
    return value === "zip" ? "zip" : value === "html" ? "html" : "auto";
  }

  function normalizePersistedIoChartMode(value) {
    return value === "average" ? "average" : "total";
  }

  function persistHistoryUiPreferences() {
    storeJson(HISTORY_UI_STORAGE_KEY, {
      timeframeHours: state.history.timeframeHours,
      ioChartMode: state.history.ioChartMode,
    });
  }

  function persistExportUiPreferences() {
    storeJson(EXPORT_UI_STORAGE_KEY, {
      redactSensitive: state.export.redactSensitive,
      packaging: state.export.packaging,
      allowOversize: state.export.allowOversize,
    });
  }

  function exportableStorageViews() {
    return getMainUiStorageViewRuntimeOptions();
  }

  function exportableLiveEnclosures() {
    return (state.snapshot.enclosures || []).filter((enclosure) => enclosure && enclosure.id);
  }

  function selectedExportEnclosureIds() {
    const currentId = currentLiveEnclosureId();
    if (!state.export.includeLiveEnclosures) {
      return [];
    }
    const availableIds = new Set(exportableLiveEnclosures().map((enclosure) => enclosure.id).filter(Boolean));
    const selectedIds = state.export.selectedEnclosureIds.filter((enclosureId) => availableIds.has(enclosureId));
    if (currentId && availableIds.has(currentId) && !selectedIds.includes(currentId)) {
      selectedIds.unshift(currentId);
    }
    return selectedIds;
  }

  function selectedExportStorageViewIds() {
    if (!state.export.includeStorageViews) {
      return [];
    }
    const availableIds = new Set(exportableStorageViews().map((view) => view.id).filter(Boolean));
    return state.export.selectedStorageViewIds.filter((viewId) => availableIds.has(viewId));
  }

  function snapshotExportRequestPayload() {
    const includeHistoryPanel = Boolean(state.history.panelOpen && isHistoryAvailable());
    return {
      selected_slot: state.selectedSlot,
      selected_storage_view_id: state.selectedStorageViewRuntimeId || null,
      history_window_hours: currentHistoryWindowHours(),
      history_panel_open: includeHistoryPanel,
      io_chart_mode: state.history.ioChartMode,
      redact_sensitive: state.export.redactSensitive,
      packaging: state.export.packaging,
      allow_oversize: state.export.allowOversize,
      include_live_enclosures: state.export.includeLiveEnclosures,
      enclosure_ids: selectedExportEnclosureIds(),
      include_storage_views: state.export.includeStorageViews,
      storage_view_ids: selectedExportStorageViewIds(),
    };
  }

  function snapshotExportEstimateBasisKey() {
    const payload = snapshotExportRequestPayload();
    delete payload.packaging;
    delete payload.allow_oversize;
    return JSON.stringify({
      selected_system_id: state.selectedSystemId || null,
      selected_enclosure_id: state.selectedEnclosureId || null,
      source_generation: state.snapshotExportSourceGeneration || 0,
      request: payload,
    });
  }

  function invalidateSnapshotExportEstimate() {
    state.export.estimate.requestToken += 1;
    state.export.estimate.loading = false;
    state.export.estimate.error = null;
    state.export.estimate.data = null;
    state.export.estimate.retryNote = null;
    state.export.estimate.retryAtMs = 0;
  }

  function invalidateSnapshotExportEstimateIfBasisChanged(previousBasisKey) {
    if (snapshotExportEstimateBasisKey() === previousBasisKey) {
      return false;
    }
    invalidateSnapshotExportEstimate();
    return true;
  }

  function advanceSnapshotExportSourceGeneration() {
    state.snapshotExportSourceGeneration = (state.snapshotExportSourceGeneration || 0) + 1;
    invalidateSnapshotExportEstimate();
  }

  function estimatePackagingLabel(packaging) {
    if (packaging === "zip") {
      return "ZIP";
    }
    if (packaging === "html") {
      return "HTML";
    }
    if (packaging === "oversize") {
      return "Oversize";
    }
    return "n/a";
  }

  function estimateCurrentPackagingLabel(estimate) {
    if (!estimate) {
      return "n/a";
    }
    if (estimate.selected_packaging === "auto") {
      if (estimate.auto_packaging === "html") {
        return "Automatic: HTML file";
      }
      if (estimate.auto_packaging === "zip") {
        return "Automatic: ZIP file";
      }
      if (estimate.allow_oversize) {
        return "Automatic: ZIP file over the limit";
      }
      return "Automatic: too large";
    }
    return estimatePackagingLabel(estimate.effective_packaging || estimate.selected_packaging);
  }

  function estimateCurrentPackagingMeta(estimate) {
    if (!estimate) {
      return "Too large";
    }
    if (estimate.selected_size_label) {
      if (estimate.selected_within_limit) {
        return estimate.selected_size_label;
      }
      if (estimate.selected_allowed) {
        return `${estimate.selected_size_label} (over the limit)`;
      }
    }
    if (estimate.auto_packaging === "oversize") {
      return `ZIP ${estimate.zip_size_label || "n/a"} (over the limit)`;
    }
    return "Too large";
  }

  function buildEstimateAdvice(estimate) {
    if (!estimate) {
      return "Live estimate is unavailable right now. Export can still run with the current settings.";
    }
    const targetLabel = estimate.size_limit_label || "24 MiB";
    const downsamplingPart = estimate.history_omitted ? "" : estimate.history_coverage_note
      ? ` ${estimate.history_coverage_note}`
      : estimate.downsampling_label && estimate.downsampling_label !== "None"
        ? ` ${estimate.downsampling_note || `History will be thinned to fit (${estimate.downsampling_label}).`}`
        : "";
    const tooLargeAdvice = "Shorten the history window, mask serial numbers, or allow a larger file.";

    if (estimate.selected_packaging === "auto") {
      if (estimate.auto_packaging === "html") {
        return `Estimated ${estimate.html_size_label || "n/a"}: an HTML file under ${targetLabel}.${downsamplingPart}`;
      }
      if (estimate.auto_packaging === "zip") {
        return `The HTML file would be over ${targetLabel}, so a ZIP file of about ${estimate.zip_size_label || "n/a"} will be saved instead.${downsamplingPart}`;
      }
      if (estimate.allow_oversize) {
        return `Both HTML and ZIP are over ${targetLabel}. Larger files are allowed, so a ZIP file of about ${estimate.zip_size_label || "n/a"} will be saved.${downsamplingPart}`;
      }
      return `Too large: both HTML and ZIP are over ${targetLabel}. ${tooLargeAdvice}${downsamplingPart}`;
    }

    if (estimate.selected_packaging === "html") {
      if (estimate.selected_within_limit) {
        return `Estimated ${estimate.selected_size_label || estimate.html_size_label || "n/a"}: an HTML file under ${targetLabel}.${downsamplingPart}`;
      }
      if (estimate.selected_allowed) {
        return `The HTML file is estimated at ${estimate.selected_size_label || estimate.html_size_label} and is over ${targetLabel}. Larger files are allowed, so it can still be saved.${downsamplingPart}`;
      }
      return `Too large: the HTML file is estimated at ${estimate.selected_size_label || estimate.html_size_label}, over ${targetLabel}. Choose Automatic or ZIP file, shorten the history window, mask serial numbers, or allow a larger file.${downsamplingPart}`;
    }

    if (estimate.selected_packaging === "zip") {
      if (estimate.selected_within_limit) {
        return `Estimated ${estimate.selected_size_label || estimate.zip_size_label || "n/a"}: a ZIP file under ${targetLabel}.${downsamplingPart}`;
      }
      if (estimate.selected_allowed) {
        return `The ZIP file is estimated at ${estimate.selected_size_label || estimate.zip_size_label} and is over ${targetLabel}. Larger files are allowed, so it can still be saved.${downsamplingPart}`;
      }
      return `Too large: the ZIP file is estimated at ${estimate.selected_size_label || estimate.zip_size_label}, over ${targetLabel}. ${tooLargeAdvice}${downsamplingPart}`;
    }

    return "Estimate ready.";
  }

  function estimatePackagingSizeDetails(estimate, packaging) {
    if (packaging === "html") {
      return {
        bytes: Number.isFinite(Number(estimate.html_size_bytes)) ? Number(estimate.html_size_bytes) : null,
        label: estimate.html_size_label || null,
        withinLimit: Boolean(estimate.html_within_limit),
      };
    }
    if (packaging === "zip") {
      return {
        bytes: Number.isFinite(Number(estimate.zip_size_bytes)) ? Number(estimate.zip_size_bytes) : null,
        label: estimate.zip_size_label || null,
        withinLimit: Boolean(estimate.zip_within_limit),
      };
    }
    return { bytes: null, label: null, withinLimit: false };
  }

  function estimateEffectivePackagingForSelection(estimate, requestedPackaging, allowOversize) {
    if (requestedPackaging === "html" || requestedPackaging === "zip") {
      return requestedPackaging;
    }
    if (estimate.auto_packaging === "html" || estimate.auto_packaging === "zip") {
      return estimate.auto_packaging;
    }
    return allowOversize ? "zip" : null;
  }

  function updateSnapshotExportEstimateSelectionFromCache() {
    const estimate = state.export.estimate.data;
    if (!estimate) {
      return false;
    }

    const requestedPackaging = normalizePersistedPackaging(state.export.packaging);
    const allowOversize = Boolean(state.export.allowOversize);
    const effectivePackaging = estimateEffectivePackagingForSelection(estimate, requestedPackaging, allowOversize);
    const selected = estimatePackagingSizeDetails(estimate, effectivePackaging);
    const hasSelectedSize = selected.bytes !== null || Boolean(selected.label);

    state.export.estimate.requestToken += 1;
    state.export.estimate.loading = false;
    state.export.estimate.error = null;
    state.export.estimate.data = {
      ...estimate,
      selected_packaging: requestedPackaging,
      effective_packaging: effectivePackaging,
      selected_size_bytes: selected.bytes,
      selected_size_label: selected.label,
      selected_within_limit: selected.withinLimit,
      selected_allowed: Boolean(hasSelectedSize && (selected.withinLimit || allowOversize)),
      allow_oversize: allowOversize,
    };
    return true;
  }

  function renderSnapshotExportEstimate() {
    if (!exportSnapshotEstimate) {
      return;
    }
    const estimateState = state.export.estimate;
    if (estimateState.loading && !estimateState.data) {
      // A retry of a "still refreshing" answer says so while it waits (#1144).
      exportSnapshotEstimate.innerHTML = estimateState.retryNote
        ? `<p class="snapshot-export-estimate-message">Estimating export size... ${escapeHtml(estimateState.retryNote)}</p>`
        : '<p class="snapshot-export-estimate-message">Estimating export size...</p>';
      return;
    }
    if (estimateState.retryAtMs && !estimateState.data) {
      exportSnapshotEstimate.innerHTML = `<p class="snapshot-export-estimate-message">${escapeHtml(estimateState.retryNote)}</p>`;
      return;
    }
    if (estimateState.error && !estimateState.data) {
      exportSnapshotEstimate.innerHTML = `<p class="snapshot-export-estimate-message warning">${escapeHtml(estimateState.error)}</p>`;
      return;
    }
    const estimate = estimateState.data;
    if (!estimate) {
      exportSnapshotEstimate.innerHTML = "";
      return;
    }

    let inventoryMessage = estimate.inventory_note || "";
    if (estimate.inventory_read_at) {
      const localTime = formatTimestamp(estimate.inventory_read_at);
      // Delay and retained-layout notes already date their inventory in UTC.
      // A different shelf's note must not hide the oldest inventory read time.
      const readAt = new Date(estimate.inventory_read_at);
      const utcTime = Number.isNaN(readAt.getTime()) ? "" : `${readAt.toISOString().slice(0, 19).replace("T", " ")} UTC`;
      inventoryMessage = utcTime && inventoryMessage.includes(utcTime)
        ? inventoryMessage.replaceAll(utcTime, localTime)
        : [inventoryMessage, `Inventory read at ${localTime}.`].filter(Boolean).join(" ");
    }
    if (estimate.partial) {
      const unread = estimate.unread_smart_bays;
      const details = [unread ? `SMART unread for ${unread} ${unread === 1 ? "bay" : "bays"}.` : "",
        inventoryMessage, estimate.selected_within_limit === false
          ? `This estimate is already over ${estimate.size_limit_label}. ${estimate.allow_oversize ? "Larger files are allowed." : "Shorten the history window or allow a larger file."}`
          : "", "Download checks the final file size."];
      exportSnapshotEstimate.innerHTML = `<p class="snapshot-export-estimate-message">Partial estimate: HTML ${escapeHtml(estimate.html_size_label)}, ZIP ${escapeHtml(estimate.zip_size_label)}. ${escapeHtml(details.filter(Boolean).join(" "))}</p>`;
      return;
    }
    const selectedTone = !estimate.selected_packaging || estimate.selected_within_limit
      ? "ok"
      : estimate.selected_allowed ? "warning" : "error";
    const adviceClass = selectedTone === "ok"
      ? "snapshot-export-estimate-message"
      : `snapshot-export-estimate-message ${selectedTone}`;
    exportSnapshotEstimate.innerHTML = `
      <div class="snapshot-export-estimate-grid">
        <div class="snapshot-export-estimate-card">
          <span class="snapshot-export-estimate-label">HTML</span>
          <span class="snapshot-export-estimate-value">${escapeHtml(estimate.html_size_label || "n/a")}</span>
          <span class="snapshot-export-estimate-meta">${escapeHtml(estimate.html_within_limit ? "OK" : "Too large")}</span>
        </div>
        <div class="snapshot-export-estimate-card">
          <span class="snapshot-export-estimate-label">ZIP</span>
          <span class="snapshot-export-estimate-value">${escapeHtml(estimate.zip_size_label || "n/a")}</span>
          <span class="snapshot-export-estimate-meta">${escapeHtml(estimate.zip_within_limit ? "OK" : "Too large")}</span>
        </div>
        <div class="snapshot-export-estimate-card ${selectedTone === "error" ? "error" : selectedTone === "warning" ? "warning" : ""}">
          <span class="snapshot-export-estimate-label">Will save</span>
          <span class="snapshot-export-estimate-value">${escapeHtml(estimateCurrentPackagingLabel(estimate))}</span>
          <span class="snapshot-export-estimate-meta">${escapeHtml(estimateCurrentPackagingMeta(estimate))}</span>
        </div>
        <div class="snapshot-export-estimate-card">
          <span class="snapshot-export-estimate-label">History detail</span>
          <span class="snapshot-export-estimate-value">${escapeHtml(estimate.history_omitted ? "Omitted" : estimate.history_coverage === "truncated" ? "Incomplete" : estimate.history_coverage === "unknown" ? "Unverified" : estimate.downsampling_label && estimate.downsampling_label !== "None" ? estimate.downsampling_label : "Full")}</span>
          <span class="snapshot-export-estimate-meta">${escapeHtml(`${estimate.metric_sample_count ?? 0} samples / ${estimate.event_count ?? 0} events`)}</span>
        </div>
      </div>
      <p class="${adviceClass}">${escapeHtml(buildEstimateAdvice(estimate))}</p>
      ${inventoryMessage ? `<p class="snapshot-export-estimate-message">${escapeHtml(inventoryMessage)}</p>` : ""}
    `;
  }

  function syncExportCheckboxRows(container, attribute, items) {
    const existing = new Map(Array.from(container.querySelectorAll(`input[${attribute}]`))
      .map(input => [input.getAttribute(attribute), input.closest("label")]));
    const retained = new Set();
    items.forEach((item, index) => {
      let row = existing.get(item.id);
      if (!row) {
        row = document.createElement("label");
        row.className = "snapshot-export-view-option";
        const input = document.createElement("input");
        input.type = "checkbox";
        input.setAttribute(attribute, item.id);
        row.append(input, document.createElement("span"));
      }
      retained.add(row);
      const input = row.querySelector("input");
      input.checked = item.checked;
      input.disabled = item.disabled;
      const span = row.querySelector("span");
      const label = `${escapeHtml(item.label)}${item.meta ? `<small>${escapeHtml(item.meta)}</small>` : ""}`;
      if (span.innerHTML !== label) span.innerHTML = label;
      // Do not detach/reinsert unchanged controls: native keyboard focus stays put.
      if (container.children[index] !== row) container.insertBefore(row, container.children[index] || null);
    });
    Array.from(container.children).forEach(row => { if (!retained.has(row)) row.remove(); });
  }

  function renderSnapshotExportScopeControls() {
    if (exportIncludeEnclosuresToggle && exportEnclosureSelection) {
      const enclosures = exportableLiveEnclosures();
      const currentId = currentLiveEnclosureId();
      const selectedIds = new Set(selectedExportEnclosureIds());
      exportIncludeEnclosuresToggle.checked = state.export.includeLiveEnclosures;
      exportIncludeEnclosuresToggle.disabled = enclosures.length <= 1 || state.export.running;
      exportEnclosureSelection.classList.toggle("hidden", !(state.export.includeLiveEnclosures || state.export.enclosureSelectionExpanded) || enclosures.length <= 1);
      syncExportCheckboxRows(exportEnclosureSelection, "data-export-enclosure-id", enclosures.length <= 1 ? [] : enclosures.map(enclosure => ({
        id: enclosure.id,
        label: enclosure.label || enclosure.id,
        checked: selectedIds.has(enclosure.id) || enclosure.id === currentId,
        disabled: enclosure.id === currentId || state.export.running,
        meta: enclosure.id === currentId ? "Current enclosure, always included"
          : (Number.isFinite(Number(enclosure.slot_count)) ? `${Number(enclosure.slot_count)} bays` : ""),
      })));
    }
    if (!exportIncludeViewsToggle || !exportViewSelection) return;
    const views = exportableStorageViews();
    const selectedIds = new Set(selectedExportStorageViewIds());
    exportIncludeViewsToggle.checked = state.export.includeStorageViews;
    exportIncludeViewsToggle.disabled = !views.length || state.export.running;
    exportViewSelection.classList.toggle("hidden", !(state.export.includeStorageViews || state.export.viewSelectionExpanded) || !views.length);
    syncExportCheckboxRows(exportViewSelection, "data-export-storage-view-id", views.map(view => ({
      id: view.id,
      label: view.label || view.id,
      checked: selectedIds.has(view.id),
      disabled: state.export.running,
      meta: [storageViewKindLabel(view), view.template_label || view.template_id].filter(Boolean).join(" / "),
    })));
  }

  async function refreshSnapshotExportEstimate() {
    if (state.snapshotMode || !exportSnapshotDialog || !exportSnapshotDialog.open) {
      return;
    }
    const estimateBasisKey = snapshotExportEstimateBasisKey();
    const cached = state.export.estimate.data;
    if (cached?._estimate_basis_key === estimateBasisKey && !cached.partial && updateSnapshotExportEstimateSelectionFromCache()) {
      syncSnapshotExportDialog();
      return;
    }
    const retryAtMs = state.export.estimate.retryAtMs || 0;
    const nextToken = state.export.estimate.requestToken + 1;
    state.export.estimate.requestToken = nextToken;
    state.export.estimate.loading = true;
    state.export.estimate.error = null;
    state.export.estimate.data = null;
    state.export.estimate.retryNote = null;
    syncSnapshotExportDialog();

    const isCurrent = () => (
      nextToken === state.export.estimate.requestToken
      && estimateBasisKey === snapshotExportEstimateBasisKey()
    );
    const superseded = {};
    try {
      const delayMs = Math.max(0, retryAtMs - Date.now());
      if (delayMs) {
        state.export.estimate.retryNote = `The inventory is still refreshing. Trying again in ${Math.ceil(delayMs / 1000)} s.`;
        syncSnapshotExportDialog();
        await waitMs(delayMs);
        if (!isCurrent() || !exportSnapshotDialog.open) return;
      }
      // A retryable 503 (the inventory is still refreshing) is retried, with
      // the wait shown, while the dialog stays open on the same basis (#1144).
      const estimate = await retryBusyRead(async () => {
        state.export.estimate.retryAtMs = 0;
        const { response, body: payload } = await globalThis.fetchPage(buildScopedUrl("/api/export/enclosure-snapshot/estimate"), {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(snapshotExportRequestPayload()),
        }, { isCurrent });
        if (!isCurrent()) {
          return superseded;
        }
        if (!response.ok) {
          const failure = new Error(payload?.detail || `Estimate failed with ${response.status}`);
          failure.status = response.status;
          failure.retryAfterSeconds = retryAfterSecondsFrom(response);
          throw failure;
        }
        return payload;
      }, {
        isCurrent: () => isCurrent() && Boolean(exportSnapshotDialog?.open),
        onRetry: (attempt, delayMs) => {
          state.export.estimate.retryNote = busyReadRetryMessage(attempt, delayMs);
          syncSnapshotExportDialog();
        },
      });
      if (estimate === superseded) {
        return;
      }
      state.export.estimate.data = {
        ...estimate,
        _estimate_basis_key: estimateBasisKey,
      };
      state.export.estimate.error = null;
    } catch (error) {
      if (!isCurrent()) {
        return;
      }
      const delayMs = snapshotExportRetryDelayMs(error);
      if (delayMs !== null) {
        state.export.estimate.retryAtMs = Date.now() + delayMs;
        state.export.estimate.retryNote = "The inventory is still refreshing. Retry the estimate when ready.";
      } else {
        state.export.estimate.error = `Live estimate unavailable: ${error.message || error}`;
      }
      state.export.estimate.data = null;
    } finally {
      if (nextToken === state.export.estimate.requestToken) {
        state.export.estimate.loading = false;
        state.export.estimate.retryNote = state.export.estimate.retryAtMs
          ? "The inventory is still refreshing. Retry the estimate when ready." : null;
        syncSnapshotExportDialog();
      }
    }
  }

  function snapshotExportSelectionDescription() {
    const payload = snapshotExportRequestPayload();
    if (payload.selected_storage_view_id) {
      const view = getStorageViewRuntimeById(payload.selected_storage_view_id);
      const slot = view?.slots?.find(item => item.slot_index === payload.selected_slot);
      const name = view?.label || "Selected storage view";
      if (!payload.storage_view_ids.includes(payload.selected_storage_view_id)) {
        return `${name} is not included. Its slot selection will be cleared in the snapshot.`;
      }
      return slot
        ? `${name} slot ${slot.slot_label || slot.slot_index} will stay selected in the snapshot.`
        : `${name} has no selected slot. The snapshot will open without a slot selection.`;
    }
    const slot = getSlotById(payload.selected_slot);
    return slot
      ? `Slot ${slot.slot_label} will stay selected in the snapshot.`
      : "No slot is currently selected, so the snapshot will open with no bay preselected.";
  }

  function syncSnapshotExportDialog() {
    if (!exportSnapshotNote) {
      return;
    }
    renderSnapshotExportScopeControls();
    for (const control of [exportRedactToggle, exportPackagingSelect, exportAllowOversizeToggle]) {
      if (control) control.disabled = state.export.running;
    }
    const scopeLabel =
      getSelectedEnclosureOption()?.label ||
      state.snapshot.selected_enclosure_label ||
      state.snapshot.selected_enclosure_id ||
      "current enclosure";
    const selectedEnclosureCount = selectedExportEnclosureIds().length;
    const selectedViewCount = selectedExportStorageViewIds().length;
    const includedParts = [
      selectedEnclosureCount > 1
        ? `${selectedEnclosureCount} enclosures`
        : scopeLabel,
      selectedViewCount
        ? `${selectedViewCount} saved view${selectedViewCount === 1 ? "" : "s"}`
        : "",
    ].filter(Boolean);

    const parts = [
      `Includes ${includedParts.join(" and ")}.`,
      `History: ${formatHistoryWindowDescription(currentHistoryWindowHours())}.`,
      state.export.packaging === "zip"
        ? "Saved as a ZIP file."
        : state.export.packaging === "html"
          ? "Saved as an HTML file."
          : "Saved as an HTML file, or as a ZIP file if the HTML file is over the size limit.",
      state.export.allowOversize
        ? "Files over the size limit are allowed."
        : "Kept under about 24 MB.",
      state.export.redactSensitive
        ? "Host and enclosure names, IP addresses, serial numbers and disk IDs are partly hidden."
        : "All real names, IP addresses, serial numbers and disk IDs are included.",
    ];
    parts.push(snapshotExportSelectionDescription());
    const historyOmitted = state.export.estimate.data?.history_omitted ?? !isHistoryAvailable();
    if (historyOmitted) parts.push("History is unavailable and will be omitted.");
    if (!historyOmitted && state.export.estimate.data?.history_coverage_note) {
      parts.push(state.export.estimate.data.history_coverage_note);
    }
    if (!historyOmitted && state.export.estimate.data?.downsampling_label && state.export.estimate.data.downsampling_label !== "None") {
      parts.push(`History will be thinned (${state.export.estimate.data.downsampling_label.toLowerCase()}) to get closer to the size limit.`);
    }
    if (state.export.estimate.error) {
      parts.push(state.export.estimate.error);
    }
    if (state.export.downloadRetryAtMs) {
      parts.push(state.export.running ? "Waiting to retry the download. Choose Cancel to stop waiting."
        : "The inventory is still refreshing. Retry the download when ready.");
    }
    exportSnapshotNote.textContent = parts.join(" ");
    if (exportSnapshotWindowHint) {
      if (!historyOmitted) {
        exportSnapshotWindowHint.textContent = `Change the export range in the History drawer. Current range: ${formatHistoryWindowDescription(currentHistoryWindowHours())}.`;
      } else {
        exportSnapshotWindowHint.textContent = "History is currently unavailable, so this snapshot will be exported without historical samples or events.";
      }
    }
    renderSnapshotExportEstimate();
    if (exportSnapshotConfirm) {
      const estimate = state.export.estimate.data;
      const shouldBlock = Boolean(estimate && !estimate.partial && !estimate.selected_allowed);
      exportSnapshotConfirm.textContent = state.export.downloadRetryAtMs ? "Retry download" : "Download copy";
      exportSnapshotConfirm.disabled = state.export.running || shouldBlock
        || (state.export.estimate.loading && !state.export.estimate.retryNote);
    }
    if (exportEstimateRetry) {
      exportEstimateRetry.classList.toggle("hidden", !state.export.estimate.retryAtMs);
      exportEstimateRetry.disabled = state.export.running || state.export.estimate.loading;
    }
  }

  function openSnapshotExportDialog() {
    if (!exportSnapshotDialog) {
      void exportEnclosureSnapshot();
      return;
    }
    if (exportRedactToggle) {
      exportRedactToggle.checked = state.export.redactSensitive;
    }
    if (exportPackagingSelect) {
      exportPackagingSelect.value = state.export.packaging;
    }
    if (exportAllowOversizeToggle) {
      exportAllowOversizeToggle.checked = state.export.allowOversize;
    }
    if (state.export.includeLiveEnclosures && selectedExportEnclosureIds().length <= 1) {
      state.export.selectedEnclosureIds = exportableLiveEnclosures().map((enclosure) => enclosure.id).filter(Boolean);
    }
    if (state.export.includeStorageViews && !state.export.selectedStorageViewIds.length) {
      state.export.selectedStorageViewIds = exportableStorageViews().map((view) => view.id).filter(Boolean);
    }
    // Start each dialog from inclusion state; row deselection must not collapse a focused list.
    state.export.enclosureSelectionExpanded = state.export.includeLiveEnclosures;
    state.export.viewSelectionExpanded = state.export.includeStorageViews;
    syncSnapshotExportDialog();
    if (typeof exportSnapshotDialog.showModal === "function") {
      if (!exportSnapshotDialog.open) {
        exportSnapshotDialog.showModal();
      }
    }
    void refreshSnapshotExportEstimate();
  }

  function closeSnapshotExportDialog() {
    state.export.dialogGeneration = (state.export.dialogGeneration || 0) + 1;
    if (state.export.downloadRetryAtMs) setStatus("Download retry cancelled.");
    else if (state.export.running) setStatus("Download cancelled.");
    if (state.export.running) state.export.downloadController.abort();
    // A cancelled wait owns no request. An active POST stays locked until finally.
    if (state.export.downloadRetryAtMs) state.export.running = false;
    state.export.downloadRetryAtMs = 0;
    if (exportSnapshotDialog && exportSnapshotDialog.open) {
      exportSnapshotDialog.close();
    }
  }

  function getSelectedHistorySmartEntry() {
    const selectedStorageView = getSelectedStorageViewRuntime();
    const storageViewSlot = selectedStorageView ? getSelectedStorageViewRuntimeSlot(state.selectedSlot) : null;
    if (selectedStorageView) {
      return {
        slotLike: storageViewSlot,
        smartEntry: getStorageViewSmartSummaryEntry(selectedStorageView, storageViewSlot),
      };
    }

    const liveSlot = getSlotById(state.selectedSlot);
    return {
      slotLike: liveSlot,
      smartEntry: getSmartSummaryEntry(liveSlot),
    };
  }

  function buildHistoryNoteText(payload, windowHours = null, referenceTimestampMs = Date.now()) {
    const notes = [];
    const { slotLike, smartEntry } = getSelectedHistorySmartEntry();
    const smartMessage = smartEntry?.data?.message;
    if (smartMessage) {
      notes.push(smartMessage);
    }

    const ataHistoryCounterNote = (
      smartEntry?.data?.transport_protocol === "ATA"
      && ((payload?.metrics?.bytes_read || []).length || (payload?.metrics?.bytes_written || []).length)
    )
      ? "Read/write totals are lifetime counters from the disk. Lifetime shows the stored totals; Rate shows the change per hour between samples."
      : null;
    if (ataHistoryCounterNote) {
      notes.push(ataHistoryCounterNote);
    }

    const lowHourAnnualizedNote = (
      Number.isInteger(smartEntry?.data?.power_on_hours)
      && smartEntry.data.power_on_hours < (24 * 30)
      && (Number.isInteger(smartEntry?.data?.bytes_read) || Number.isInteger(smartEntry?.data?.bytes_written))
    )
      ? "Annualized read/write stays hidden until the disk has at least about 30 days of power-on time."
      : null;
    if (lowHourAnnualizedNote) {
      notes.push(lowHourAnnualizedNote);
    }

    const enduranceEstimateNote = Number.isInteger(smartEntry?.data?.estimated_remaining_bytes_written)
      ? "Remaining write endurance is a projection from the current write rate and the NVMe percentage-used value."
      : null;
    if (enduranceEstimateNote) {
      notes.push(enduranceEstimateNote);
    }

    const temperatureSamples = Number(payload?.sample_counts?.temperature_c);
    const slowMetricCounts = ["bytes_read", "bytes_written", "annualized_bytes_read", "annualized_bytes_written", "power_on_hours"]
      .map((metricName) => Number(payload?.sample_counts?.[metricName]))
      .filter((count) => Number.isFinite(count) && count > 0);
    if (
      Number.isFinite(temperatureSamples)
      && slowMetricCounts.length
      && slowMetricCounts.some((count) => count < temperatureSamples)
    ) {
      notes.push("Read/write totals update less often than temperature.");
    }

    const hasCounterScaleBreak =
      hasHistoryCounterScaleDiscontinuity("bytes_read", payload?.metrics?.bytes_read || [], windowHours, referenceTimestampMs)
      || hasHistoryCounterScaleDiscontinuity("bytes_written", payload?.metrics?.bytes_written || [], windowHours, referenceTimestampMs);
    if (hasCounterScaleBreak) {
      notes.push("Read/write history includes an older sample on a different scale, so Rate may take a few samples to settle.");
    }

    const diskHistory = payload?.disk_history;
    const historyHomes = Array.isArray(diskHistory?.homes) ? diskHistory.homes : [];
    if (diskHistory?.followed && historyHomes.length) {
      const placeOf = (home) => JSON.stringify([home?.system_id, home?.enclosure_key, home?.slot]);
      const priorHomes = historyHomes
        .filter((home) => home?.sample_count && placeOf(home) !== placeOf(diskHistory.current_home))
        .map((home) => {
          const systemLabel = home.system_label || home.system_id || "unknown system";
          const enclosureLabel = home.enclosure_label || home.enclosure_id || "unknown enclosure";
          const slotLabel = home.slot_label || home.slot;
          const last = new Date(home.last_seen_at || "");
          const until = Number.isNaN(last.getTime()) ? "" : ` until ${last.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" })}`;
          return `${systemLabel} / ${enclosureLabel} / bay ${slotLabel}${until}`;
        });
      if (priorHomes.length) {
        notes.push(`Includes readings from before this disk moved: ${priorHomes.join("; ")}.`);
      }
    }

    return notes.join(" ");
  }

  function buildHistoryDrawerContext(slot) {
    if (!slot) {
      return "";
    }
    const fragments = [`Slot ${slot.slot_label}`];
    if (slot.device_name) {
      fragments.push(slot.device_name);
    } else if (slot.serial) {
      fragments.push(slot.serial);
    }
    const systemLabel = getSelectedSystemOption()?.label || state.snapshot.selected_system_label || null;
    const scopeLabel = slot.history_scope_label || null;
    const sourceLabel = slot.history_source_label || null;
    const enclosureLabel =
      scopeLabel ||
      slot.enclosure_label ||
      slot.enclosure_name ||
      slot.enclosure_id ||
      getSelectedEnclosureOption()?.label ||
      state.snapshot.selected_enclosure_label ||
      null;
    if (systemLabel) {
      fragments.push(systemLabel);
    }
    if (enclosureLabel) {
      fragments.push(enclosureLabel);
    }
    if (sourceLabel && sourceLabel !== enclosureLabel) {
      fragments.push(sourceLabel);
    }
    return fragments.join(" | ");
  }

  function renderHistoryChart(target, labelTarget, samples, metricName, emptyMessage, windowHours, referenceTimestampMs = Date.now()) {
    if (!target) {
      return;
    }

    const ordered = filterHistorySamplesToWindow(samples, windowHours, referenceTimestampMs);
    if (labelTarget) {
      labelTarget.textContent = ordered.length
        ? `${ordered.length} sample${ordered.length === 1 ? "" : "s"} / ${formatHistoryWindowDescription(windowHours)}`
        : formatHistoryWindowDescription(windowHours);
    }
    if (!ordered.length) {
      const scopedMessage = windowHours === null
        ? emptyMessage
        : `No ${metricName === "temperature_c" ? "temperature" : "history"} samples in ${formatHistoryWindowLabel(windowHours)} yet.`;
      target.innerHTML = `<div class="history-chart-empty">${escapeHtml(scopedMessage)}</div>`;
      return;
    }

    const values = ordered.map((sample) => Number(sample.value));
    const width = 320;
    const height = 120;
    const padding = 10;
    const scale = buildHistoryChartScale([ordered]);
    const pointPairs = buildHistoryChartPoints(ordered, scale, width, height, padding);
    const pointString = pointPairs.map(([x, y]) => `${x.toFixed(2)},${y.toFixed(2)}`).join(" ");
    const latestValue = values[values.length - 1];
    const areaPoints = [
      `${pointPairs[0][0].toFixed(2)},${(height - padding).toFixed(2)}`,
      pointString,
      `${pointPairs[pointPairs.length - 1][0].toFixed(2)},${(height - padding).toFixed(2)}`,
    ].join(" ");
    const firstObserved = ordered[0]?.observed_at ? formatTimestamp(ordered[0].observed_at) : "n/a";
    const lastObserved = ordered[ordered.length - 1]?.observed_at ? formatTimestamp(ordered[ordered.length - 1].observed_at) : "n/a";
    const pointMarkup = buildHistoryPointHoverMarkup(
      pointPairs,
      ordered,
      "history-dot",
      (sample) => `${formatTimestamp(sample?.observed_at)}\n${formatHistoryMetricValue(metricName, sample?.value)}`
    );

    target.innerHTML = `
      <div class="history-chart-shell">
        <div class="history-chart-meta">
          <span>Latest ${escapeHtml(formatHistoryMetricValue(metricName, latestValue))}</span>
          <span>Min ${escapeHtml(formatHistoryMetricValue(metricName, scale.minValue))}</span>
          <span>Max ${escapeHtml(formatHistoryMetricValue(metricName, scale.maxValue))}</span>
        </div>
        <svg viewBox="0 0 ${width} ${height}" class="history-chart-svg" role="img" aria-label="${escapeHtml(metricName)} history">
          <line class="history-grid-line" x1="${padding}" y1="${padding}" x2="${width - padding}" y2="${padding}"></line>
          <line class="history-grid-line" x1="${padding}" y1="${height / 2}" x2="${width - padding}" y2="${height / 2}"></line>
          <line class="history-grid-line" x1="${padding}" y1="${height - padding}" x2="${width - padding}" y2="${height - padding}"></line>
          <polygon class="history-area" points="${areaPoints}"></polygon>
          <polyline class="history-line" points="${pointString}"></polyline>
          ${pointMarkup}
        </svg>
        <div class="history-chart-meta">
          <span>First ${escapeHtml(firstObserved)}</span>
          <span>Latest ${escapeHtml(lastObserved)}</span>
        </div>
      </div>
    `;
  }

  function renderHistoryReadWriteChart(
    target,
    labelTarget,
    readSamples,
    writeSamples,
    mode = "total",
    windowHours = null,
    referenceTimestampMs = Date.now()
  ) {
    if (!target) {
      return;
    }

    const orderedRead = mode === "average"
      ? filterHistorySamplesToWindow(buildHistoryRateSamples("bytes_read", readSamples), windowHours, referenceTimestampMs)
      : filterHistorySamplesToWindow(readSamples, windowHours, referenceTimestampMs);
    const orderedWrite = mode === "average"
      ? filterHistorySamplesToWindow(buildHistoryRateSamples("bytes_written", writeSamples), windowHours, referenceTimestampMs)
      : filterHistorySamplesToWindow(writeSamples, windowHours, referenceTimestampMs);
    if (labelTarget) {
      const labelParts = [];
      if (orderedRead.length) {
        labelParts.push(`${orderedRead.length} ${mode === "average" ? "read rate samples" : "read counter samples"}`);
      }
      if (orderedWrite.length) {
        labelParts.push(`${orderedWrite.length} ${mode === "average" ? "write rate samples" : "write counter samples"}`);
      }
      labelParts.push(formatHistoryWindowDescription(windowHours));
      labelTarget.textContent = labelParts.join(" / ");
    }
    if (!orderedRead.length && !orderedWrite.length) {
      const emptyMessage = mode === "average"
        ? `Read and write rate mode needs at least two slower SMART samples inside ${formatHistoryWindowDescription(windowHours)}.`
        : `No read or write lifetime totals in ${formatHistoryWindowDescription(windowHours)} yet.`;
      target.innerHTML = `<div class="history-chart-empty">${escapeHtml(emptyMessage)}</div>`;
      return;
    }

    const width = 320;
    const height = 120;
    const padding = 10;
    const scale = buildHistoryChartScale([orderedRead, orderedWrite]);
    const writePoints = orderedWrite.length ? buildHistoryChartPoints(orderedWrite, scale, width, height, padding) : [];
    const readPoints = orderedRead.length ? buildHistoryChartPoints(orderedRead, scale, width, height, padding) : [];
    const firstObserved = [orderedWrite[0]?.observed_at, orderedRead[0]?.observed_at]
      .filter(Boolean)
      .sort((left, right) => new Date(left).getTime() - new Date(right).getTime())[0];
    const lastObserved = [
      orderedWrite[orderedWrite.length - 1]?.observed_at,
      orderedRead[orderedRead.length - 1]?.observed_at,
    ]
      .filter(Boolean)
      .sort((left, right) => new Date(right).getTime() - new Date(left).getTime())[0];
    const writeLatestValue = orderedWrite.length ? Number(orderedWrite[orderedWrite.length - 1].value) : null;
    const readLatestValue = orderedRead.length ? Number(orderedRead[orderedRead.length - 1].value) : null;
    const writeAverage = formatHistoryAverage("bytes_written", writeSamples, windowHours, "Write Rate", referenceTimestampMs);
    const readAverage = formatHistoryAverage("bytes_read", readSamples, windowHours, "Read Rate", referenceTimestampMs);
    const readPrimaryLabel = mode === "average"
      ? formatHistoryRateValue(readLatestValue)
      : formatHistoryMetricValue("bytes_read", readLatestValue);
    const writePrimaryLabel = mode === "average"
      ? formatHistoryRateValue(writeLatestValue)
      : formatHistoryMetricValue("bytes_written", writeLatestValue);
    const readWindowDelta = formatHistoryWindowDelta("bytes_read", readSamples, windowHours, "Read Delta", referenceTimestampMs);
    const writeWindowDelta = formatHistoryWindowDelta("bytes_written", writeSamples, windowHours, "Write Delta", referenceTimestampMs);
    const chartAriaLabel = mode === "average" ? "Read and write rate history" : "Read and write lifetime counter history";
    const readPointMarkup = buildHistoryPointHoverMarkup(
      readPoints,
      orderedRead,
      "history-dot history-dot-read",
      (sample) => `${formatTimestamp(sample?.observed_at)}\nRead ${mode === "average" ? formatHistoryRateValue(sample?.value) : formatHistoryMetricValue("bytes_read", sample?.value)}`
    );
    const writePointMarkup = buildHistoryPointHoverMarkup(
      writePoints,
      orderedWrite,
      "history-dot history-dot-write",
      (sample) => `${formatTimestamp(sample?.observed_at)}\nWrite ${mode === "average" ? formatHistoryRateValue(sample?.value) : formatHistoryMetricValue("bytes_written", sample?.value)}`
    );

    target.innerHTML = `
        <div class="history-chart-shell">
          <div class="history-chart-meta">
          ${readLatestValue !== null ? `<span class="history-legend-chip"><i class="history-legend-swatch read"></i>${escapeHtml(mode === "average" ? `Read Rate ${readPrimaryLabel}` : `Read Lifetime ${readPrimaryLabel}`)}</span>` : ""}
          ${mode === "average"
            ? (readAverage ? `<span>${escapeHtml(readAverage)}</span>` : "")
            : (readWindowDelta ? `<span>${escapeHtml(readWindowDelta)}</span>` : "")}
          ${writeLatestValue !== null ? `<span class="history-legend-chip"><i class="history-legend-swatch write"></i>${escapeHtml(mode === "average" ? `Write Rate ${writePrimaryLabel}` : `Write Lifetime ${writePrimaryLabel}`)}</span>` : ""}
          ${mode === "average"
            ? (writeAverage ? `<span>${escapeHtml(writeAverage)}</span>` : "")
            : (writeWindowDelta ? `<span>${escapeHtml(writeWindowDelta)}</span>` : "")}
        </div>
        <svg viewBox="0 0 ${width} ${height}" class="history-chart-svg" role="img" aria-label="${escapeHtml(chartAriaLabel)}">
          <line class="history-grid-line" x1="${padding}" y1="${padding}" x2="${width - padding}" y2="${padding}"></line>
          <line class="history-grid-line" x1="${padding}" y1="${height / 2}" x2="${width - padding}" y2="${height / 2}"></line>
          <line class="history-grid-line" x1="${padding}" y1="${height - padding}" x2="${width - padding}" y2="${height - padding}"></line>
          ${writePoints.length ? `<polyline class="history-line history-line-write" points="${writePoints.map(([x, y]) => `${x.toFixed(2)},${y.toFixed(2)}`).join(" ")}"></polyline>` : ""}
          ${readPoints.length ? `<polyline class="history-line history-line-read" points="${readPoints.map(([x, y]) => `${x.toFixed(2)},${y.toFixed(2)}`).join(" ")}"></polyline>` : ""}
          ${writePointMarkup}
          ${readPointMarkup}
        </svg>
        <div class="history-chart-meta">
          <span>First ${escapeHtml(firstObserved ? formatTimestamp(firstObserved) : "n/a")}</span>
          <span>Latest ${escapeHtml(lastObserved ? formatTimestamp(lastObserved) : "n/a")}</span>
        </div>
      </div>
    `;
  }

  function renderHistoryEvents(events, windowHours, referenceTimestampMs = Date.now()) {
    if (!historyEventList) {
      return;
    }
    const filteredEvents = filterHistoryEventsToWindow(events, windowHours, referenceTimestampMs);
    if (!filteredEvents.length) {
      historyEventList.innerHTML = Array.isArray(events) && events.length && windowHours !== null
        ? `<div class="warning-item muted compact">No slot-change events in ${escapeHtml(formatHistoryWindowLabel(windowHours))}.</div>`
        : '<div class="warning-item muted compact">No slot-change events have been recorded for this bay yet.</div>';
      return;
    }

    historyEventList.innerHTML = filteredEvents
      .map((event) => {
        let detailText = "";
        try {
          const details = JSON.parse(event.details_json || "{}");
          const fragments = Object.values(details).map((detail) => {
            const previousValue = formatHistoryScalar(detail?.previous);
            const currentValue = formatHistoryScalar(detail?.current);
            return `${detail?.label || "Value"}: ${previousValue} -> ${currentValue}`;
          });
          detailText = fragments.join(" | ");
        } catch (error) {
          detailText = "";
        }

        return `
          <div class="history-event-item">
            <div class="history-event-head">
              <span class="history-event-type">${escapeHtml(historyEventTypeLabel(event.event_type))}</span>
              <span class="history-event-time">${escapeHtml(formatTimestamp(event.observed_at))}</span>
            </div>
            <div class="history-event-summary">${escapeHtml(`${event.previous_value || "n/a"} -> ${event.current_value || "n/a"}`)}</div>
            ${detailText ? `<div class="history-event-detail">${escapeHtml(detailText)}</div>` : ""}
          </div>
        `;
      })
      .join("");
  }

  function historyFreshnessNote(freshness) {
    if (!freshness?.state) {
      return "";
    }
    const fetchedAt = Number(freshness.fetchedAt) > 0
      ? formatTimestamp(new Date(Number(freshness.fetchedAt)).toISOString())
      : "an unknown time";
    if (freshness.state === "fresh") {
      return "";
    }
    if (freshness.state === "refreshing") {
      return `Refreshing history saved ${fetchedAt}.`;
    }
    if (freshness.state === "stale") {
      const errorDetail = freshness.error ? ` Refresh failed: ${freshness.error}.` : "";
      return `Showing history from ${fetchedAt}.${errorDetail}`;
    }
    if (freshness.state === "unavailable") {
      return "History is unavailable.";
    }
    return "";
  }

  function renderHistoryPanel() {
    if (!detailHistoryPanel || !historyToggleButton) {
      return;
    }

    const historyTarget = getSelectedHistoryTarget();
    const retryButton = document.getElementById("history-retry-button");
    if (retryButton) {
      retryButton.classList.toggle("hidden", !state.history.panelError);
      retryButton.disabled = state.history.panelLoading;
    }
    const slot = historyTarget?.slot || null;
    const windowHours = currentHistoryWindowHours();
    const referenceTimestampMs = currentHistoryReferenceTimestampMs();
    historyIoModeButtons.forEach((button) => {
      button.classList.toggle("active", button.dataset.historyIoMode === state.history.ioChartMode);
      button.setAttribute("aria-pressed", String(button.dataset.historyIoMode === state.history.ioChartMode));
    });
    if (historyTimeframeSelect) {
      historyTimeframeSelect.value = windowHours === null ? "all" : String(windowHours);
    }

    const shouldShowButton = Boolean(slot) && isHistoryAvailable();
    historyToggleButton.classList.toggle("hidden", !shouldShowButton);
    historyToggleButton.textContent = state.history.panelOpen ? "Hide History" : "History";
    historyToggleButton.setAttribute("aria-expanded", String(shouldShowButton && state.history.panelOpen));
    if (historyDrawerTitle) {
      historyDrawerTitle.textContent = slot ? `Slot ${slot.slot_label} History` : "Slot History";
    }
    if (historyDrawerContext) {
      historyDrawerContext.textContent = buildHistoryDrawerContext(slot);
    }
    if (historyCloseButton) {
      historyCloseButton.classList.toggle("hidden", !slot || !shouldShowButton || !state.history.panelOpen);
    }

    if (!slot || !shouldShowButton || !state.history.panelOpen) {
      detailHistoryPanel.classList.add("hidden");
      return;
    }

    detailHistoryPanel.classList.remove("hidden");
    detailHistoryEmpty.classList.add("hidden");
    detailHistoryLoading.classList.add("hidden");
    detailHistoryError.classList.add("hidden");
    detailHistoryError.classList.remove("error");
    detailHistoryContent.classList.add("hidden");
    detailHistoryError.textContent = "";
    if (detailHistoryNote) {
      detailHistoryNote.classList.add("hidden");
      detailHistoryNote.textContent = "";
    }

    const payload = getCachedHistoryPayload(historyTarget);
    detailHistorySummary.textContent = payload?.available ? buildHistorySummary(payload, windowHours, referenceTimestampMs) : "";

    if (state.history.panelLoading && !payload) {
      detailHistoryLoading.classList.remove("hidden");
      detailHistorySummary.textContent = "Loading history...";
      return;
    }

    if (state.history.panelError && !payload) {
      detailHistoryError.textContent = state.history.panelError;
      detailHistoryError.classList.add("error");
      detailHistoryError.classList.remove("hidden");
      detailHistorySummary.textContent = "History query failed. Use Retry History to try again.";
      return;
    }

    if (!payload) {
      detailHistoryEmpty.classList.remove("hidden");
      return;
    }

    if (!payload.available) {
      detailHistoryError.textContent = payload.detail || "History is unavailable for this slot.";
      detailHistoryError.classList.remove("hidden");
      return;
    }

    detailHistoryContent.classList.remove("hidden");
    if (state.history.panelLoading) {
      detailHistoryLoading.classList.remove("hidden");
      detailHistorySummary.textContent = "Refreshing cached history...";
    }
    if (state.history.panelError) {
      detailHistoryError.textContent = `Cached history is stale. Refresh failed: ${state.history.panelError}`;
      detailHistoryError.classList.remove("hidden");
    }
    const historyNote = [
      historyFreshnessNote(state.history.panelFreshness),
      buildHistoryNoteText(payload, windowHours, referenceTimestampMs),
    ].filter(Boolean).join(" ");
    if (detailHistoryNote) {
      detailHistoryNote.textContent = historyNote;
      detailHistoryNote.classList.toggle("hidden", !historyNote);
    }
    historyMetricGrid.innerHTML = [
      historyMetricCard("Temperature", "temperature_c", payload, windowHours, referenceTimestampMs),
      historyMetricCard("Bytes Read", "bytes_read", payload, windowHours, referenceTimestampMs),
      historyMetricCard("Bytes Written", "bytes_written", payload, windowHours, referenceTimestampMs),
      historyMetricCard("Annualized Read", "annualized_bytes_read", payload, windowHours, referenceTimestampMs),
      historyMetricCard("Annualized Write", "annualized_bytes_written", payload, windowHours, referenceTimestampMs),
      historyMetricCard("Power On", "power_on_hours", payload, windowHours, referenceTimestampMs),
    ].join("");

    renderHistoryChart(
      historyTemperatureChart,
      historyTemperatureLabel,
      payload.metrics?.temperature_c || [],
      "temperature_c",
      "Temperature history will appear here after a few collection cycles.",
      windowHours,
      referenceTimestampMs
    );
    renderHistoryReadWriteChart(
      historyIoChart,
      historyIoLabel,
      payload.metrics?.bytes_read || [],
      payload.metrics?.bytes_written || [],
      state.history.ioChartMode,
      windowHours,
      referenceTimestampMs
    );
    renderHistoryEvents(payload.events || [], windowHours, referenceTimestampMs);
  }

  function isHistoryStatusCurrent() {
    const fetchedAt = Number(state.history.statusFetchedAt) || 0;
    return state.history.checked && fetchedAt > 0 && Date.now() - fetchedAt <= HISTORY_STATUS_CACHE_TTL_MS;
  }

  async function refreshHistoryStatus(silent = true) {
    const setStatus = readStatus();
    if (state.snapshotMode) {
      state.history.loading = false;
      state.history.checked = true;
      renderStatus();
      renderHistoryPanel();
      return;
    }
    if (!state.history.configured) {
      state.history.loading = false;
      state.history.checked = true;
      state.history.available = false;
      state.history.detail = null;
      state.history.counts = {};
      state.history.collector = {};
      renderStatus();
      renderHistoryPanel();
      return;
    }

    if (isHistoryStatusCurrent()) {
      renderStatus();
      renderHistoryPanel();
      return;
    }

    if (state.history.statusRefreshPromise) {
      await state.history.statusRefreshPromise;
      return;
    }

    state.history.loading = true;
    renderStatus();

    state.history.statusRefreshPromise = (async () => {
      try {
        const payload = await fetchJson("/api/history/status");
        const generationChanged = updateHistoryStatusGeneration(payload);
        state.history.checked = true;
        state.history.available = Boolean(payload.available);
        state.history.detail = payload.detail || null;
        state.history.counts = payload.counts || {};
        state.history.collector = payload.collector || {};
        if (generationChanged && state.history.panelOpen) {
          void loadHistoryForSelectedSlot(false);
        }
      } catch (error) {
        state.history.checked = true;
        state.history.available = false;
        state.history.detail = error.message || String(error);
        state.history.counts = {};
        state.history.collector = {};
        if (!silent) {
          setStatus(`History status check failed: ${state.history.detail}`, "error");
        }
      } finally {
        state.history.loading = false;
        state.history.statusFetchedAt = Date.now();
        state.history.statusRefreshPromise = null;
      }
      if (!state.history.available) {
        state.history.panelOpen = false;
      }

      renderStatus();
      renderHistoryPanel();
      ensureHeatmapData();
    })();
    await state.history.statusRefreshPromise;
  }

  async function loadHistoryForSelectedSlot(force = false) {
    const historyTarget = getSelectedHistoryTarget();
    if (!historyTarget || !historyTarget.slot || !isHistoryAvailable()) {
      return;
    }

    const { slot, cacheKey, fetchUrl } = historyTarget;
    const requestToken = ++state.history.panelRequestToken;
    if (state.snapshotMode) {
      state.history.panelLoading = false;
      state.history.panelError = null;
      renderHistoryPanel();
      return;
    }
    const cachedEntry = getLiveHistoryCacheEntry(cacheKey);
    const panelCacheWasMarkedStale = (
      state.history.panelFreshness?.state === "stale"
      && state.history.panelFreshness?.fetchedAt === cachedEntry?.fetchedAt
    );
    if (!force && cachedEntry?.freshness === "fresh" && !panelCacheWasMarkedStale) {
      state.history.panelLoading = false;
      state.history.panelError = null;
      state.history.panelFreshness = {
        state: "fresh",
        fetchedAt: cachedEntry.fetchedAt,
      };
      renderHistoryPanel();
      return;
    }

    state.history.panelLoading = true;
    state.history.panelError = null;
    state.history.panelFreshness = cachedEntry?.payload
      ? { state: "refreshing", fetchedAt: cachedEntry.fetchedAt }
      : null;
    renderHistoryPanel();

    try {
      await fetchLiveHistoryPayload({ slot, cacheKey, fetchUrl });
      const activeTarget = getSelectedHistoryTarget();
      if (requestToken !== state.history.panelRequestToken || !activeTarget || cacheKey !== activeTarget.cacheKey) {
        return;
      }
      const refreshedEntry = getLiveHistoryCacheEntry(cacheKey);
      state.history.panelFreshness = refreshedEntry
        ? { state: "fresh", fetchedAt: refreshedEntry.fetchedAt }
        : { state: "unavailable" };
    } catch (error) {
      const activeTarget = getSelectedHistoryTarget();
      if (requestToken === state.history.panelRequestToken && activeTarget?.cacheKey === cacheKey) {
        state.history.panelError = error.message || String(error);
        state.history.panelFreshness = cachedEntry?.payload
          ? {
              state: "stale",
              fetchedAt: cachedEntry.fetchedAt,
              error: state.history.panelError,
            }
          : { state: "unavailable", error: state.history.panelError };
      }
    } finally {
      const activeTarget = getSelectedHistoryTarget();
      if (requestToken === state.history.panelRequestToken && activeTarget?.cacheKey === cacheKey) {
        state.history.panelLoading = false;
        renderHistoryPanel();
      }
    }
  }

  function buildSmartNoteText(slotLike, smartEntry) {
    const smartMessage = smartEntry?.data?.keptNote || smartEntry?.data?.message;
    const ledControlNote = (
      !slotLike?.led_supported
      && String(slotLike?.led_reason || "").trim()
      && state.writePolicy?.mode !== "read_only"
    )
      ? String(slotLike.led_reason).trim()
      : null;
    const ataVolumeCounterNote = (
      smartEntry?.data?.transport_protocol === "ATA"
      && (Number.isInteger(smartEntry?.data?.bytes_read) || Number.isInteger(smartEntry?.data?.bytes_written))
    )
      ? "Read/write totals are lifetime counters from the disk and can be higher than current pool usage, for example after a rebuild."
      : null;
    const lowHourAnnualizedNote = (
      Number.isInteger(smartEntry?.data?.power_on_hours)
      && smartEntry.data.power_on_hours < (24 * 30)
      && (Number.isInteger(smartEntry?.data?.bytes_read) || Number.isInteger(smartEntry?.data?.bytes_written))
    )
      ? "Annualized read/write is hidden until the disk has at least about 30 days of power-on time."
      : null;
    const enduranceEstimateNote = Number.isInteger(smartEntry?.data?.estimated_remaining_bytes_written)
      ? "Remaining write endurance is a projection from the current write rate and the NVMe percentage-used value."
      : null;
    // While a "still refreshing" SMART read waits to retry (#1144).
    const retryNote = (smartEntry?.loading || smartEntry?.refreshing) ? smartEntry.retryNote : null;
    // A failed read keeps the last reading (#1161). Say so, with the time of that reading.
    const lastReading = smartEntry?.readAt ? `the reading from ${formatTimestamp(new Date(smartEntry.readAt).toISOString())}` : "the last reading";
    const keptNote = smartEntry?.keptAfter && smartEntry.data?.available !== false
      ? (smartEntry.timedOut
        ? `SMART did not answer within ${Math.round((smartEntry.timeoutMs ?? SMART_SUMMARY_REQUEST_TIMEOUT_MS) / 1000)} s; showing ${lastReading}.`
        : `SMART was not read again: ${smartEntry.keptAfter.replace(/[.\s]*$/, "")}. Showing ${lastReading}.`)
      : null;
    const reading = smartEntry?.data?.health_read_at && diskHealthView(slotLike, smartEntry.data, state.snapshotExportMeta?.generated_at).at;
    const observed = reading && `SMART health read ${formatTimestamp(reading)}${smartEntry.refreshing || smartEntry.data.retainedHealth ? " (last clear result)" : ""}.`;
    return [retryNote, keptNote, observed, smartMessage, ledControlNote, ataVolumeCounterNote, lowHourAnnualizedNote, enduranceEstimateNote].filter(Boolean).join(" ");
  }

  // A SMART read that missed its deadline shows as unavailable with a Retry
  // button instead of an endless Loading (#1161). Retry asks again at once;
  // otherwise the bay follows the normal SMART cache interval.
  function renderDetailSmartNote(text, smartEntry, ensureSmart) {
    const canRetry = Boolean(smartEntry?.timedOut && !smartEntry.loading && !smartEntry.refreshing && !state.snapshotMode);
    state.detailSmartRetry = canRetry ? { entry: smartEntry, ensureSmart } : null;
    detailSmartNote.textContent = text || "";
    detailSmartNote.classList.toggle("hidden", !text);
    if (!text || !canRetry) return;
    const retryButton = document.createElement("button");
    retryButton.type = "button";
    retryButton.id = "detail-smart-retry-button";
    retryButton.className = "button secondary small detail-smart-retry";
    retryButton.textContent = "Retry SMART";
    detailSmartNote.append(" ", retryButton);
  }

  function retryDetailSmartSummary() {
    const retry = state.detailSmartRetry;
    if (!retry || !retry.entry.timedOut || retry.entry.loading || retry.entry.refreshing) return;
    state.detailSmartRetry = null;
    // Age the settled timeout so the ordinary request path asks again; an
    // in-flight owner is never touched.
    retry.entry.requestedAt = 0;
    void retry.ensureSmart();
    renderDetail();
  }

  function renderEmptyDetailState(message, { showDetailSecondary = true } = {}) {
    detailEmpty.textContent = message;
    detailEmpty.classList.remove("hidden");
    detailContent.classList.add("hidden");
    detailKvGrid.innerHTML = "";
    detailSmartNote.classList.add("hidden");
    detailSmartNote.textContent = "";
    state.detailSmartRetry = null;
    detailSecondary.classList.toggle("hidden", !showDetailSecondary);
    detailLedControls.classList.add("hidden");
    renderTopologyContext(null);
    renderMultipathContext(null);
    resetMappingForm();
    if (mappingEmpty) {
      mappingEmpty.classList.remove("hidden");
    }
    mappingForm.classList.add("hidden");
    setMappingFormEnabled(false);
    ledButtons.forEach((button) => {
      button.disabled = true;
    });
    if (historyToggleButton) {
      historyToggleButton.classList.add("hidden");
    }
    if (detailHistoryPanel) {
      detailHistoryPanel.classList.add("hidden");
    }
    renderHistoryPanel();
  }

  function mappingFormScopeKey(slot) {
    return [
      state.selectedSystemId || state.snapshot?.selected_system_id || "",
      state.selectedEnclosureId || state.snapshot?.selected_enclosure_id || "",
      state.selectedStorageViewRuntimeId || "",
      slot?.slot ?? "",
    ].join("|");
  }

  function mappingEditorHasUnsavedChanges() {
    return Boolean(
      state.mappingFormDirty
      && mappingForm
      && !mappingForm.classList.contains("hidden")
    );
  }

  function markMappingFormDirty() {
    state.mappingDraftRevision = (state.mappingDraftRevision || 0) + 1;
    if (state.mappingFormDirty) {
      return;
    }
    state.mappingFormDirty = true;
    scheduleAutoRefresh();
    renderTimingSurfaces();
  }

  function confirmMappingDraftDiscard() {
    if (!mappingEditorHasUnsavedChanges()) {
      return true;
    }
    if (!window.confirm("You have unsaved changes for this bay. Discard them?")) {
      setNotice("Selection change canceled. Your unsaved changes were kept.");
      return false;
    }
    state.mappingFormScopeKey = null;
    state.mappingFormValuesKey = null;
    state.mappingFormBaseRevision = null;
    state.mappingFormDirty = false;
    if (state.refreshesInFlight === 0) {
      scheduleAutoRefresh();
    }
    renderTimingSurfaces();
    return true;
  }

  function syncMappingFormForSlot(slot) {
    const scopeKey = mappingFormScopeKey(slot);
    const sameScope = state.mappingFormScopeKey === scopeKey;
    // A retained draft keeps the revision that owned its original values, even
    // when a confirmed manual refresh updates the inventory behind the form.
    if (sameScope && state.mappingFormDirty) {
      return;
    }
    const wasDirty = state.mappingFormDirty;
    // Editing a note must not replace a disputed assignment with the disk on screen.
    if (slot.raw_status?.saved_assignment) slot = { ...slot, ...slot.raw_status.saved_assignment };
    const valuesKey = JSON.stringify([
      slot.serial || "", slot.device_name || "", slot.gptid || "", slot.notes || "",
    ]);
    if (!sameScope || state.mappingFormValuesKey !== valuesKey) {
      mappingForm.serial.value = slot.serial || "";
      mappingForm.device_name.value = slot.device_name || "";
      mappingForm.gptid.value = slot.gptid || "";
      mappingForm.notes.value = slot.notes || "";
    }
    state.mappingFormScopeKey = scopeKey;
    state.mappingFormValuesKey = valuesKey;
    state.mappingFormBaseRevision = slot.mapping_revision || null;
    state.mappingFormDirty = false;
    if (wasDirty && state.refreshesInFlight === 0) {
      scheduleAutoRefresh();
    }
  }

  function renderMappingEditorForSlot(slot) {
    const mappingSupported = slot?.mapping_supported !== false;
    if (mappingEmpty) {
      mappingEmpty.textContent = mappingSupported
        ? "Click a bay to save which disk sits in it."
        : (slot.mapping_reason
          || "This disk has no fixed bay, so it cannot be assigned.");
      mappingEmpty.classList.toggle("hidden", mappingSupported);
    }
    mappingForm.classList.toggle("hidden", !mappingSupported);
    setMappingFormEnabled(mappingSupported && !state.snapshotMode);
  }

  function mappingImportUnavailableReason() {
    const enclosure = getSelectedEnclosureOption();
    if (enclosure?.kind !== "virtual" && !String(enclosure?.id || "").startsWith("virtual-system:")) {
      return null;
    }
    return "Backups cannot be restored here because this system has no physical enclosure.";
  }

  function renderMappingImportControl() {
    const snapshotModeActive = typeof state !== "undefined" && Boolean(state.snapshotMode);
    const reason = snapshotModeActive
      ? "Bay assignment backups cannot be changed in an offline copy."
      : mappingImportUnavailableReason();
    if (typeof exportMappingsButton !== "undefined" && exportMappingsButton) {
      exportMappingsButton.disabled = snapshotModeActive;
      exportMappingsButton.title = snapshotModeActive ? reason : "";
    }
    const policyBlocked = typeof writePolicyAllowsWrites === "function" && !writePolicyAllowsWrites();
    if (importMappingsButton) {
      importMappingsButton.disabled = Boolean(reason) || policyBlocked;
      importMappingsButton.title = reason || (policyBlocked ? writePolicyReason() : "");
    }
    if (mappingImportUnavailable) {
      mappingImportUnavailable.textContent = reason || "";
      mappingImportUnavailable.classList.toggle("hidden", !reason);
    }
  }

  function renderLiveSlotDetail(slot, options = {}) {
    const detailTitle = options.detailTitle || slotLocationLabel(slot);
    if (typeof options.ensureSmart === "function") {
      void options.ensureSmart();
    } else {
      void ensureSmartSummary(slot);
    }
    const smartEntry = (typeof options.getSmartEntry === "function" ? options.getSmartEntry() : options.smartEntry)
      || getSmartSummaryEntry(slot);
    const showSasTransportFields = shouldShowSasTransportFields(slot, smartEntry);
    const showLinkRate = showSasTransportFields || formatLinkRateValue(smartEntry) !== "n/a";
    const showQuantastorContext = currentPlatform() === "quantastor";
    const showLedControls = !state.snapshotMode && (slot.led_supported || slot.identify_active);

    detailEmpty.classList.add("hidden");
    detailContent.classList.remove("hidden");
    detailSecondary.classList.remove("hidden");
    detailLedControls.classList.toggle("hidden", !showLedControls);
    renderMappingEditorForSlot(slot);
    detailSlotTitle.textContent = detailTitle;
    showBayHealth(slot, diskHealthView(slot, smartEntry?.data, state.snapshotExportMeta?.generated_at));
    detailKvGrid.innerHTML = isEmptyBay(slot)
      ? '<p class="detail-empty-bay">This bay is empty.</p>'
        + kvRowIfMeaningful("Assignment warning", slot.raw_status?.assignment_warning)
      : [
        kvRow("Device", slot.device_name),
        kvRow("Serial", slot.serial, true),
        kvRowIfMeaningful("Model", slot.model),
        kvRow("Size", slot.size_human || "not read yet"),
        kvRowIfMeaningful("Enclosure descriptor", !slot.size_human ? slot.raw_status?.reported_size : null),
        kvRowIfMeaningful(persistentIdLabel(slot), slot.gptid, true),
        kvRowIfMeaningful("Namespace EUI64", formatNamespaceEui64Value(slot, smartEntry), true),
        kvRowIfMeaningful("Namespace NGUID", formatNamespaceNguidValue(smartEntry), true),
        kvRow(currentPlatform() === "linux" ? "Mount" : "Pool", slot.pool_name),
        kvRowIfMeaningful(currentPlatform() === "linux" ? "Array" : "Vdev", slot.vdev_name),
        kvRowIfMeaningful(currentPlatform() === "linux" ? "Role" : "Class", slot.vdev_class),
        kvRowIfMeaningful("Topology", slot.topology_label),
        showQuantastorContext ? kvRowIfMeaningful("Presented By", formatQuantastorContextValue(slot, "presented_by_label")) : "",
        showQuantastorContext ? kvRowIfMeaningful("Pool Active On", formatQuantastorContextValue(slot, "pool_owner_label")) : "",
        showQuantastorContext ? kvRowIfMeaningful("I/O Fence On", formatQuantastorContextValue(slot, "fence_owner_label")) : "",
        showQuantastorContext ? kvRowIfMeaningful("Visible On", formatVisibleOnValue(slot)) : "",
        showQuantastorContext ? kvRowIfMeaningful("SES Host", formatSesHostValue(slot)) : "",
        kvRow(state.snapshotMode ? "Health at capture" : "Health", formatSlotHealth(slot.health), false, slotHealthTitle(slot.health)),
        kvRowIfMeaningful("Temp", formatTemperatureValue(slot, smartEntry)),
        kvRowIfMeaningful(
          state.snapshotMode ? "SMART Status at capture" : "SMART Status",
          formatSmartHealthStatusValue(smartEntry),
        ),
        kvRowIfMeaningful("Enclosure", slot.enclosure_label || slot.enclosure_name || slot.enclosure_id),
        kvRowIfMeaningful("LED", ledStatusLabel(slot)),
        kvRowIfMeaningful("Bay reported by", mappingSourceLabel(slot.mapping_source, currentPlatform())),
        kvRowIfMeaningful("Assignment warning", slot.raw_status?.assignment_warning),
        kvRowIfMeaningful("Notes", slot.notes),
        smartDetailsDisclosure([
          kvRowIfMeaningful("Warning Temp", formatWarningTemperatureValue(smartEntry)),
          kvRowIfMeaningful("Critical Temp", formatCriticalTemperatureValue(smartEntry)),
          kvRowIfMeaningful("Last SMART Test", formatLastSmartTestValue(slot, smartEntry)),
          kvRowIfMeaningful("Power On", formatPowerOnValue(smartEntry)),
          kvRowIfMeaningful("Power Cycles", formatPowerCycleValue(smartEntry)),
          kvRowIfMeaningful("Power-On Resets", formatPowerOnResetsValue(smartEntry)),
          kvRowIfMeaningful("Sector Size", formatSectorSizeValue(slot, smartEntry)),
          kvRowIfMeaningful("Rotation", formatRotationValue(smartEntry)),
          kvRowIfMeaningful("Form Factor", formatFormFactorValue(smartEntry)),
          kvRowIfMeaningful("Firmware", formatFirmwareValue(smartEntry)),
          kvRowIfMeaningful("Protocol Version", formatProtocolVersionValue(smartEntry)),
          kvRowIfMeaningful("Endurance", formatEnduranceValue(smartEntry)),
          kvRowIfMeaningful("Available Spare", formatAvailableSpareValue(smartEntry)),
          kvRowIfMeaningful("TRIM", formatTrimSupportedValue(smartEntry)),
          kvRowIfMeaningful("Bytes Read", formatBytesReadValue(smartEntry)),
          kvRowIfMeaningful("Bytes Written", formatBytesWrittenValue(smartEntry)),
          kvRowIfMeaningful("Annualized Read", formatAnnualizedReadValue(smartEntry)),
          kvRowIfMeaningful("Annualized Write", formatAnnualizedWriteValue(smartEntry)),
          kvRowIfMeaningful("Est. TBW Left", formatEstimatedRemainingWriteValue(smartEntry)),
          kvRowIfMeaningful("Read Commands", formatReadCommandsValue(smartEntry)),
          kvRowIfMeaningful("Write Commands", formatWriteCommandsValue(smartEntry)),
          kvRowIfMeaningful("Media Errors", formatMediaErrorsValue(smartEntry)),
          kvRowIfMeaningful("Predictive Errors", formatPredictiveErrorsValue(smartEntry)),
          kvRowIfMeaningful("Non-Medium Errors", formatNonMediumErrorsValue(smartEntry)),
          kvRowIfMeaningful(readErrorCountLabel(smartEntry), formatReadErrorCountValue(smartEntry)),
          kvRowIfMeaningful(writeErrorCountLabel(smartEntry), formatWriteErrorCountValue(smartEntry)),
          kvRowIfMeaningful("Unsafe Shutdowns", formatUnsafeShutdownsValue(smartEntry)),
          kvRowIfMeaningful("Hardware Resets", formatHardwareResetsValue(smartEntry)),
          kvRowIfMeaningful("Interface CRC Errors", formatInterfaceCrcErrorsValue(smartEntry)),
          kvRowIfMeaningful("Read Cache", formatReadCacheValue(smartEntry)),
          kvRowIfMeaningful("Writeback Cache", formatWritebackCacheValue(smartEntry)),
          kvRowIfMeaningful("Transport", formatTransportValue(smartEntry)),
          showSasTransportFields ? kvRowIfMeaningful("Logical Unit ID", formatLogicalUnitIdValue(slot, smartEntry)) : "",
          showSasTransportFields ? kvRowIfMeaningful("SAS Address", formatSasAddressValue(slot, smartEntry)) : "",
          showSasTransportFields ? kvRowIfMeaningful("Attached SAS", formatAttachedSasAddressValue(slot, smartEntry)) : "",
          showLinkRate ? kvRowIfMeaningful("Link Rate", formatLinkRateValue(smartEntry)) : "",
          renderSasPortCounters(slot, smartEntry),
          renderSataPhyEvents(smartEntry),
          kvRowIfMeaningful("SES Flags", formatSesStateValue(slot), false, slot?.raw_status?.ses_swapped ? SES_SWAP_TITLE : ""),
        ]),
      ].filter(Boolean).join("");
    detailKvGrid.querySelector(".detail-smart-details")?.addEventListener("toggle", (event) => {
      state.detailSmartExpanded = Boolean(event.target.open);
    });

    renderDetailSmartNote(
      buildSmartNoteText(slot, smartEntry),
      smartEntry,
      typeof options.ensureSmart === "function" ? options.ensureSmart : () => ensureSmartSummary(slot),
    );

    wireDetailCopyButtons();
    renderTopologyContext(slot);
    renderMultipathContext(slot);

    syncMappingFormForSlot(slot);
    ledButtons.forEach((button) => {
      const reason = ledBootstrapWriteReason(slot, button.dataset.ledAction);
      button.disabled = state.snapshotMode || !slot.led_supported || Boolean(reason);
      button.title = reason;
    });
    syncWritePolicyControls();
    renderHistoryPanel();
    if (state.history.panelOpen && isHistoryAvailable()) {
      void loadHistoryForSelectedSlot(false);
    }
  }

  function renderDetail() {
    showLightNotice();
    const selectedStorageView = getSelectedStorageViewRuntime();
    const storageViewSlot = selectedStorageView ? getSelectedStorageViewRuntimeSlot(state.selectedSlot) : null;
    if (selectedStorageView) {
      if (!storageViewSlot) {
        renderEmptyDetailState(
          isLiveStyledStorageView(selectedStorageView)
            ? "Click a bay to see its disk."
            : "Click a slot to see its disk.",
          { showDetailSecondary: isLiveStyledStorageView(selectedStorageView) }
        );
        return;
      }

      const liveBackedSlot = getLiveBackedStorageViewSlot(selectedStorageView, storageViewSlot);
      if (liveBackedSlot) {
        renderLiveSlotDetail(liveBackedSlot, {
          detailTitle: `Slot ${storageViewSlot.slot_label}`,
          getSmartEntry: () => getStorageViewSmartSummaryEntry(selectedStorageView, storageViewSlot) || getSmartSummaryEntry(liveBackedSlot),
          ensureSmart: () => getStorageViewSmartCacheKey(selectedStorageView, storageViewSlot)
            ? ensureStorageViewSmartSummary(selectedStorageView, storageViewSlot)
            : ensureSmartSummary(liveBackedSlot),
        });
        return;
      }
      if (state.storageViewsOutdated) {
        renderEmptyDetailState(withheldStorageViewText(), { showDetailSecondary: false });
        return;
      }

      if (!state.snapshotMode) {
        void ensureStorageViewSmartSummary(selectedStorageView, storageViewSlot);
      }
      const smartEntry = getStorageViewSmartSummaryEntry(selectedStorageView, storageViewSlot);

      detailEmpty.classList.add("hidden");
      detailContent.classList.remove("hidden");
      detailSecondary.classList.add("hidden");
      detailLedControls.classList.add("hidden");
      ledButtons.forEach((button) => {
        button.disabled = true;
      });
      detailSlotTitle.textContent = `${selectedStorageView.label} / ${storageViewSlot.slot_label}`;
      const health = diskHealthView(storageViewSlot, smartEntry?.data, state.snapshotExportMeta?.generated_at);
      showBayHealth(storageViewSlot, health);
      detailKvGrid.innerHTML = [
        (() => {
          const storageViewDetailSlot = {
            ...storageViewSlot,
            raw_status: {
              attached_sas_address: storageViewSlot.attached_sas_address,
            },
          };
          const showSasTransportFields = shouldShowSasTransportFields(storageViewDetailSlot, smartEntry);
          const showLinkRate = showSasTransportFields || formatLinkRateValue(smartEntry) !== "n/a";
          return [
        kvRow("Storage View", selectedStorageView.label),
        kvRow("Layout", selectedStorageView.template_label || selectedStorageView.template_id),
        kvRow("Slot", storageViewSlot.slot_label),
        kvRowIfMeaningful("Configured Size", storageViewSlot.slot_size),
        kvRow("State", health.badge || stateLabel(storageViewSlot)),
        kvRow("Device", storageViewSlot.device_name),
        kvRow("Serial", storageViewSlot.serial, true),
        kvRowIfMeaningful("Model", storageViewSlot.model),
        kvRow("Capacity", storageViewSlot.size_human || "not read yet"),
        kvRowIfMeaningful(persistentIdLabel(storageViewSlot), storageViewSlot.gptid, true),
        kvRowIfMeaningful("Namespace EUI64", formatNamespaceEui64Value(storageViewSlot, smartEntry), true),
        kvRowIfMeaningful("Namespace NGUID", formatNamespaceNguidValue(smartEntry), true),
        kvRowIfMeaningful("Pool", storageViewSlot.pool_name),
        kvRowIfMeaningful("Vdev", storageViewSlot.vdev_name),
        kvRowIfMeaningful("Class", storageViewSlot.vdev_class),
        kvRowIfMeaningful(
          state.snapshotMode ? "Health at capture" : "Health",
          formatSlotHealth(storageViewSlot.health),
          false,
          slotHealthTitle(storageViewSlot.health),
        ),
        kvRow("Temp", formatTemperatureValue(storageViewSlot, smartEntry)),
        kvRowIfMeaningful("Warning Temp", formatWarningTemperatureValue(smartEntry)),
        kvRowIfMeaningful("Critical Temp", formatCriticalTemperatureValue(smartEntry)),
        kvRow(
          state.snapshotMode ? "SMART Status at capture" : "SMART Status",
          formatSmartHealthStatusValue(smartEntry),
        ),
        kvRow("Last SMART Test", formatLastSmartTestValue(storageViewSlot, smartEntry)),
        kvRow("Power On", formatPowerOnValue(smartEntry)),
        kvRowIfMeaningful("Power Cycles", formatPowerCycleValue(smartEntry)),
        kvRowIfMeaningful("Power-On Resets", formatPowerOnResetsValue(smartEntry)),
        kvRow("Sector Size", formatSectorSizeValue(storageViewSlot, smartEntry)),
        kvRowIfMeaningful("Rotation", formatRotationValue(smartEntry)),
        kvRowIfMeaningful("SMART Form Factor", formatFormFactorValue(smartEntry)),
        kvRowIfMeaningful("Firmware", formatFirmwareValue(smartEntry)),
        kvRowIfMeaningful("Protocol Version", formatProtocolVersionValue(smartEntry)),
        kvRowIfMeaningful("Endurance", formatEnduranceValue(smartEntry)),
        kvRowIfMeaningful("Available Spare", formatAvailableSpareValue(smartEntry)),
        kvRowIfMeaningful("TRIM", formatTrimSupportedValue(smartEntry)),
        kvRowIfMeaningful("Bytes Read", formatBytesReadValue(smartEntry)),
        kvRowIfMeaningful("Bytes Written", formatBytesWrittenValue(smartEntry)),
        kvRowIfMeaningful("Annualized Read", formatAnnualizedReadValue(smartEntry)),
        kvRowIfMeaningful("Annualized Write", formatAnnualizedWriteValue(smartEntry)),
        kvRowIfMeaningful("Est. TBW Left", formatEstimatedRemainingWriteValue(smartEntry)),
        kvRowIfMeaningful("Read Commands", formatReadCommandsValue(smartEntry)),
        kvRowIfMeaningful("Write Commands", formatWriteCommandsValue(smartEntry)),
        kvRowIfMeaningful("Media Errors", formatMediaErrorsValue(smartEntry)),
        kvRowIfMeaningful("Predictive Errors", formatPredictiveErrorsValue(smartEntry)),
        kvRowIfMeaningful("Non-Medium Errors", formatNonMediumErrorsValue(smartEntry)),
        kvRowIfMeaningful(readErrorCountLabel(smartEntry), formatReadErrorCountValue(smartEntry)),
        kvRowIfMeaningful(writeErrorCountLabel(smartEntry), formatWriteErrorCountValue(smartEntry)),
        kvRowIfMeaningful("Unsafe Shutdowns", formatUnsafeShutdownsValue(smartEntry)),
        kvRowIfMeaningful("Hardware Resets", formatHardwareResetsValue(smartEntry)),
        kvRowIfMeaningful("Interface CRC Errors", formatInterfaceCrcErrorsValue(smartEntry)),
        kvRowIfMeaningful("Read Cache", formatReadCacheValue(smartEntry)),
        kvRowIfMeaningful("Writeback Cache", formatWritebackCacheValue(smartEntry)),
        kvRowIfMeaningful("Transport", formatTransportValue(smartEntry)),
        showSasTransportFields ? kvRow("Logical Unit ID", formatLogicalUnitIdValue(storageViewDetailSlot, smartEntry)) : "",
        showSasTransportFields ? kvRow("SAS Address", formatSasAddressValue(storageViewDetailSlot, smartEntry)) : "",
        showSasTransportFields ? kvRow("Attached SAS", formatAttachedSasAddressValue(storageViewDetailSlot, smartEntry)) : "",
        showLinkRate ? kvRow("Link Rate", formatLinkRateValue(smartEntry)) : "",
        renderSasPortCounters(storageViewDetailSlot, smartEntry),
        renderSataPhyEvents(smartEntry),
        kvRowIfMeaningful("Transport Address", storageViewSlot.transport_address),
        kvRowIfMeaningful("Placement", storageViewSlot.placement_key),
        kvRowIfMeaningful("Matched By", Array.isArray(storageViewSlot.match_reasons) ? storageViewSlot.match_reasons.join(", ") : null),
        kvRowIfMeaningful("Match order", storageViewSlot.assignment_rank),
        kvRowIfMeaningful("Source", storageViewSlot.source),
        kvRowIfMeaningful("Notes", storageViewRuntimeSecondaryLabel(storageViewSlot)),
          ].filter(Boolean).join("");
        })(),
      ].filter(Boolean).join("");
      wireDetailCopyButtons();
      renderDetailSmartNote(
        buildSmartNoteText(storageViewSlot, smartEntry),
        smartEntry,
        () => ensureStorageViewSmartSummary(selectedStorageView, storageViewSlot),
      );
      renderTopologyContext(null);
      renderMultipathContext(null);
      resetMappingForm();
      if (mappingEmpty) {
        mappingEmpty.classList.remove("hidden");
      }
      mappingForm.classList.add("hidden");
      setMappingFormEnabled(false);
      renderHistoryPanel();
      if (state.history.panelOpen && isHistoryAvailable()) {
        void loadHistoryForSelectedSlot(false);
      }
      return;
    }

    const slot = getSlotById(state.selectedSlot);
    if (!slot) {
      renderEmptyDetailState("Select a slot tile to view disk, pool, and mapping details.");
      return;
    }

    renderLiveSlotDetail(slot);
  }

  function renderTopologyContext(slot) {
    if (!topologyContext) {
      return;
    }

    if (!slot) {
      topologyContext.innerHTML = '<div class="warning-item muted">Select a mapped slot to inspect its vdev peers.</div>';
      if (currentPlatform() === "linux") {
        topologyContext.innerHTML = '<div class="warning-item muted">Select a mapped slot to inspect its storage peers.</div>';
      }
      return;
    }

    if (typeof slotOccupancy === "function" && slotOccupancy(slot) === "empty") {
      topologyContext.innerHTML = '<div class="warning-item muted">This bay is empty.</div>';
      return;
    }

    if (!hasStoragePeerGroup(slot)) {
      topologyContext.innerHTML = currentPlatform() === "linux"
        ? '<div class="warning-item muted">This disk is not in a RAID array.</div>'
        : '<div class="warning-item muted">This disk is not in a pool.</div>';
      return;
    }

    const vdevMembers = state.snapshot.slots
      .filter((candidate) =>
        sameStoragePeerGroup(candidate, slot) &&
        candidate.device_name
      )
      .sort((left, right) => left.slot - right.slot);

    const fallbackVdevName = slot.vdev_class === "spare" ? "spares" : slot.vdev_name;
    const ancestry = escapeHtml(slot.topology_label || `${slot.pool_name} > ${fallbackVdevName}`);
    const peerLabel = slot.vdev_class === "spare" ? "Peer Slots In This Spare Group" : "Peer Slots In This Vdev";
    const pills = vdevMembers
      .map((member) => {
        const selected = member.slot === slot.slot ? " selected" : "";
        return `
          <button type="button" class="topology-pill state-${sasFabricClassToken(member.state)}${selected}" data-topology-slot="${member.slot}">
            <span>${escapeHtml(member.slot_label)}</span>
            <small title="${escapeHtml(member.device_name || member.serial || member.state)}">${escapeHtml(member.device_name || member.serial || member.state)}</small>
          </button>
        `;
      })
      .join("");

    topologyContext.innerHTML = `
      <div class="topology-summary">
        <div class="topology-label">Selected Path</div>
        <div class="topology-path">${ancestry}</div>
      </div>
      <div class="topology-summary">
        <div class="topology-label">${peerLabel}</div>
        <div class="topology-pill-row">${pills}</div>
      </div>
    `;

    topologyContext.querySelectorAll("[data-topology-slot]").forEach((button) => {
      button.addEventListener("click", () => {
        const slotNumber = Number(button.dataset.topologySlot);
        if (!Number.isNaN(slotNumber)) {
          selectSlotForBay(slotNumber);
        }
      });
    });
  }

  function renderMultipathContext(slot) {
    if (!multipathContext) {
      return;
    }

    if (currentPlatform() === "quantastor") {
      renderQuantastorContext(slot);
      return;
    }

    if (!slot) {
      multipathContext.innerHTML = currentPlatform() === "linux"
        ? '<div class="warning-item muted">Click a disk to see its transport and path details.</div>'
        : '<div class="warning-item muted">Click a disk with more than one path to see its active and standby paths.</div>';
      return;
    }

    const multipath = slot.multipath;
    if (!multipath) {
      if (typeof slotOccupancy === "function" && slotOccupancy(slot) === "empty") {
        multipathContext.innerHTML = '<div class="warning-item muted">This bay is empty.</div>';
        return;
      }
      let message = state.snapshotMode
        ? "This disk had a single path when the copy was saved."
        : "This disk has a single path.";
      if (currentPlatform() === "core") {
        const paths = slot.observed_paths;
        const count = paths?.members?.length;
        if (count !== 1) message = count ? `Observed paths: ${count}.` : "Direct paths not read.";
        const read = state.snapshot?.geom_provider_read;
        const provider = read === true ? "No named GEOM provider reported"
          : read === false ? "GEOM provider not read" : "GEOM provider read status unknown";
        const when = state.snapshotMode && count !== 1 ? " when the copy was saved" : "";
        message += ` ${provider}${when}.`;
        if (paths?.limited) message += " Path evidence limited.";
      }
      multipathContext.innerHTML = `<div class="warning-item muted">${escapeHtml(message)}</div>`;
      return;
    }

    const activeMembers = multipath.members.filter((member) => (member.state || "").toUpperCase() === "ACTIVE");
    const passiveMembers = multipath.members.filter((member) => (member.state || "").toUpperCase() === "PASSIVE");
    const failedMembers = multipath.members.filter((member) => {
      const stateName = (member.state || "").toUpperCase();
      return stateName === "FAIL" || stateName === "FAILED";
    });
    const otherMembers = multipath.members.filter((member) => {
      const stateName = (member.state || "").toUpperCase();
      return stateName && stateName !== "ACTIVE" && stateName !== "PASSIVE" && stateName !== "FAIL" && stateName !== "FAILED";
    });

    // Keep the operator view grouped by path role so degraded shelves read as
    // "active / passive / failed" first, with oddball states falling into a
    // final catch-all bucket instead of being silently mixed together.
    const sections = [
      {
        label: activeMembers.length > 1 ? "Active Paths" : "Active Path",
        members: activeMembers,
      },
      {
        label: passiveMembers.length > 1 ? "Passive Paths" : "Passive Path",
        members: passiveMembers,
      },
      {
        label: failedMembers.length > 1 ? "Failed Paths" : "Failed Path",
        members: failedMembers,
      },
      {
        label: otherMembers.length > 1 ? "Other Member Paths" : "Other Member Path",
        members: otherMembers,
      },
    ].filter((section) => section.members.length);

    const activeControllers = summarizeControllerLabels(activeMembers);
    const passiveControllers = summarizeControllerLabels(passiveMembers);
    const failedControllers = summarizeControllerLabels(failedMembers);
    const multipathAlert = buildMultipathAlert(multipath, activeControllers, passiveControllers, failedControllers);

    multipathContext.innerHTML = `
      <div class="topology-summary">
        <div class="topology-label">Multipath Device</div>
        <div class="topology-path">${escapeHtml(multipath.device_name)}</div>
      </div>
      ${multipathAlert ? `<div class="warning-item compact">${escapeHtml(multipathAlert)}</div>` : ""}
      <div class="topology-grid">
        ${topologyInfoCard("Mode", multipath.mode)}
        ${topologyInfoCard("State", multipath.state || multipath.provider_state)}
        ${topologyInfoCard("Transport", multipath.bus)}
        ${topologyInfoCard("LUN ID", multipath.lunid)}
        ${topologyInfoCardIfPresent(activeMembers.length > 1 ? "Active HBAs" : "Active HBA", activeControllers)}
        ${topologyInfoCardIfPresent(passiveMembers.length > 1 ? "Passive HBAs" : "Passive HBA", passiveControllers)}
        ${topologyInfoCardIfPresent(failedMembers.length > 1 ? "Failed HBAs" : "Failed HBA", failedControllers)}
      </div>
      ${sections.length
        ? sections
            .map(
              (section) => `
                <div class="topology-summary">
                  <div class="topology-label">${escapeHtml(section.label)}</div>
                  <div class="topology-pill-row">${renderMultipathPills(section.members, openPathPills)}</div>
                </div>
              `
            )
            .join("")
        : `
            <div class="topology-summary">
              <div class="topology-label">Member Paths</div>
              <div class="topology-pill-row">${renderMultipathPills(multipath.members, openPathPills)}</div>
            </div>
          `}
    `;
  }

  function renderQuantastorContext(slot) {
    if (!multipathContext) {
      return;
    }

    const clusterContext = currentPlatformContext();
    if (!slot) {
      multipathContext.innerHTML = '<div class="warning-item muted">Select a slot to inspect Quantastor ownership and fencing context.</div>';
      return;
    }
    if (typeof slotOccupancy === "function" && slotOccupancy(slot) === "empty") {
      multipathContext.innerHTML = '<div class="warning-item muted">This bay is empty.</div>';
      return;
    }

    const context = operatorContext(slot);
    const visibleOnLabels = Array.isArray(context.visible_on_labels) ? context.visible_on_labels : [];
    const visibleOnMarkup = visibleOnLabels.length
      ? visibleOnLabels.map((label) => `<div class="context-chip">${escapeHtml(label)}</div>`).join("")
      : '<div class="warning-item muted compact">Only the current node has reported this disk so far.</div>';
    const clusterRows = [
      contextRow("Selected View", clusterContext.selected_view_label),
      contextRow("Cluster Master", clusterContext.master_label),
      contextRow("Peer Nodes", Array.isArray(clusterContext.peer_labels) && clusterContext.peer_labels.length ? clusterContext.peer_labels.join(", ") : null),
      contextRow(
        "I/O Fencing",
        clusterContext.io_fencing_enabled === true ? "Enabled" : clusterContext.io_fencing_enabled === false ? "Disabled" : null
      ),
    ].filter(Boolean).join("");
    const slotRows = [
      contextRow("Presented By", context.presented_by_label),
      contextRow("Pool Active On", context.pool_owner_label),
      contextRow("I/O Fence On", context.fence_owner_label),
      contextRow("Pool Device Node", context.pool_device_node_label),
      contextRow("Ownership Rev", context.ownership_revision),
    ].filter(Boolean).join("");
    const notes = Array.isArray(context.notes) ? context.notes.filter(Boolean) : [];

    multipathContext.innerHTML = `
      <div class="topology-summary">
        <div class="topology-label">Cluster State</div>
        <div class="context-grid">${clusterRows || '<div class="warning-item muted compact">No extra cluster metadata is available.</div>'}</div>
      </div>
      <div class="topology-summary">
        <div class="topology-label">Slot Ownership</div>
        <div class="context-grid">${slotRows || '<div class="warning-item muted compact">This slot has no extra ownership overlay yet.</div>'}</div>
      </div>
      <div class="topology-summary">
        <div class="topology-label">Visible On</div>
        <div class="topology-pill-row">${visibleOnMarkup}</div>
      </div>
      ${notes.map((note) => `<div class="warning-item compact">${escapeHtml(note)}</div>`).join("")}
    `;
  }

  function contextRow(label, value) {
    if (value === null || value === undefined || value === "" || value === "n/a") {
      return "";
    }
    return `
      <div class="context-row">
        <span class="context-label">${escapeHtml(label)}</span>
        <span class="context-value">${escapeHtml(value)}</span>
      </div>
    `;
  }

  function topologyInfoCard(label, value) {
    const safeValue = escapeHtml(value || "n/a");
    return `
      <div class="topology-mini-card">
        <div class="topology-label">${escapeHtml(label)}</div>
        <div class="topology-path">${safeValue}</div>
      </div>
    `;
  }

  function topologyInfoCardIfPresent(label, value) {
    if (!value) {
      return "";
    }
    return topologyInfoCard(label, value);
  }

  function summarizeControllerLabels(members) {
    const labels = Array.from(
      new Set(
        members
          .map((member) => member.controller_label)
          .filter((value) => value && value.trim())
      )
    );

    if (!labels.length) {
      return null;
    }

    return labels.join(", ");
  }

  function buildMultipathAlert(multipath, activeControllers, passiveControllers, failedControllers) {
    const stateName = (multipath.state || multipath.provider_state || "").toUpperCase();
    if (stateName !== "DEGRADED" && !failedControllers) {
      return "";
    }

    const fragments = [];
    if (activeControllers) {
      fragments.push(`active on ${activeControllers}`);
    }
    if (passiveControllers) {
      fragments.push(`standby on ${passiveControllers}`);
    }
    if (failedControllers) {
      fragments.push(`failed on ${failedControllers}`);
    }

    if (!fragments.length) {
      return "Multipath is degraded.";
    }

    return `Multipath is degraded: ${fragments.join(", ")}.`;
  }

  // #1112: a path pill is a button that opens its cut-off detail in full.
  function renderMultipathPills(members, open = new Set()) {
    if (!members.length) {
      return '<div class="warning-item muted compact">No member-path detail returned.</div>';
    }

    return members
      .map((member) => {
        const stateName = (member.state || "Unknown").toUpperCase();
        const detailParts = [stateName];
        if (member.controller_label) {
          detailParts.push(member.controller_label);
        }
        const detail = escapeHtml(detailParts.join(" / "));
        const key = `${member.device_name} ${detailParts.join(" / ")}`;
        return `
          <button type="button" class="topology-pill path-state-${sasFabricClassToken(stateName)}" data-path-pill="${escapeHtml(key)}" aria-expanded="${open.has(key)}">
            <span>${escapeHtml(member.device_name)}</span>
            <small title="${detail}">${detail}</small>
          </button>
        `;
      })
      .join("");
  }

  // The server writes read times in UTC for logs and /healthz.
  function localInventoryTimes(text) {
    return text.replace(
      /(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}) UTC/g,
      (_, day, time) => new Date(`${day}T${time}Z`).toLocaleString(),
    );
  }

  function renderWarnings() {
    const warnings = [...(state.snapshot.warnings || []), ...((!state.storageViewsOutdated && getSelectedStorageViewRuntime()?.warnings) || [])].map(localInventoryTimes);
    warningList.innerHTML = warnings.length
      ? warnings.map((warning) => `<div class="warning-item">${escapeHtml(warning)}</div>`).join("")
      : '<div class="warning-item muted">No warnings.</div>';
  }

  function snapshotSshStatus(ssh) {
    if (!ssh.enabled) {
      return { className: "status-chip snapshot", textContent: "SSH: off at capture" };
    }
    if (!ssh.ok) {
      // #1066: only optional reads failed, so the saved bay map was complete.
      return ssh.required_ok === true
        ? { className: "status-chip partial", textContent: "SSH: partial at capture" }
        : { className: "status-chip error", textContent: "SSH: error at capture" };
    }
    return { className: "status-chip snapshot", textContent: "SSH: OK at capture" };
  }

  // The API a platform's inventory is read from, or null where it has none
  // (Linux hosts and BMC-only systems are read over SSH or the BMC) (#1066).
  function platformApiName(platform) {
    const key = String(platform || "core").toLowerCase();
    if (key === "core" || key === "scale") return "TrueNAS API";
    if (key === "quantastor") return "QuantaStor API";
    if (key === "proxmox") return "Proxmox VE API";
    if (key === "esxi") return "ESXi API";
    return null;
  }

  // The API chip never says OK for an API the platform does not use; a
  // BMC-only system shows its BMC there instead (#1066).
  function apiStatusChipState(sources, platform, snapshotMode) {
    const key = String(platform || "core").toLowerCase();
    let label = platformApiName(key);
    let source = sources?.api || { ok: false, message: "Unavailable" };
    if (key === "ipmi" && sources?.bmc?.enabled) {
      label = "BMC";
      source = sources.bmc;
    }
    const used = source.enabled !== false;
    const prefix = label || "API";
    const suffix = snapshotMode ? " at capture" : "";
    let className = "status-chip";
    let stateText = "not used";
    if (used) {
      stateText = source.ok ? "OK" : source.required_ok === true ? "partial" : "error";
      className = snapshotMode && source.ok ? "status-chip snapshot" : `status-chip ${stateText.toLowerCase()}`;
    } else if (snapshotMode) {
      className = "status-chip snapshot";
    }
    let title = typeof source.message === "string" ? source.message : "";
    if (snapshotMode) {
      title = `Recorded when this copy was saved. No ${label || "API"} is connected.`;
    }
    return { className, textContent: `${prefix}: ${stateText}${suffix}`, title };
  }

  // OK, partial when only optional reads failed (`required_ok`), or error
  // when a command the bay map needs failed (#927, #1066).
  function sshStatusChipState(ssh) {
    if (!ssh.enabled) {
      // SSH that was never turned on is a normal setup, so it keeps the neutral chip style.
      return { className: "status-chip", textContent: "SSH: off" };
    }
    if (ssh.ok) {
      return { className: "status-chip ok", textContent: "SSH: OK" };
    }
    return ssh.required_ok === true
      ? { className: "status-chip partial", textContent: "SSH: partial" }
      : { className: "status-chip error", textContent: "SSH: error" };
  }

  function renderStatus() {
    const ssh = state.snapshot.sources?.ssh || { enabled: false, ok: true, message: "Disabled" };
    const apiChip = apiStatusChipState(state.snapshot.sources, currentPlatform(), state.snapshotMode);
    apiStatusChip.className = apiChip.className;
    apiStatusChip.textContent = apiChip.textContent;
    apiStatusChip.title = apiChip.title;

    if (snapshotStatusChip) {
      if (state.snapshotMode) {
        const generatedAt = state.snapshotExportMeta?.generated_at;
        snapshotStatusChip.className = "status-chip snapshot";
        snapshotStatusChip.textContent = "SNAPSHOT";
        snapshotStatusChip.title = generatedAt
          ? `Offline copy saved ${formatTimestamp(generatedAt)}.`
          : "Offline copy.";
      } else {
        snapshotStatusChip.className = "status-chip hidden";
        snapshotStatusChip.textContent = "SNAPSHOT";
        snapshotStatusChip.title = "";
      }
    }

    const rawSshMessage = typeof ssh.message === "string" ? ssh.message : "";
    const sshMessage = localInventoryTimes(rawSshMessage);
    if (state.snapshotMode) {
      const snapshotSsh = snapshotSshStatus(ssh);
      sshStatusChip.className = snapshotSsh.className;
      sshStatusChip.textContent = snapshotSsh.textContent;
      // A partial read names the optional reads that failed.
      sshStatusChip.title = [
        "Recorded when this copy was saved. No SSH session is connected.",
        ssh.enabled && !ssh.ok && ssh.required_ok === true ? sshMessage : "",
      ].filter(Boolean).join(" ");
    } else {
      const sshChip = sshStatusChipState(ssh);
      sshStatusChip.className = sshChip.className;
      sshStatusChip.textContent = sshChip.textContent;
      sshStatusChip.title = sshMessage;
    }
    state.inventoryStale = Boolean(globalThis.renderInventoryAge?.(state, platformApiName(currentPlatform()), renderStatus));

    if (historyStatusChip) {
      if (!state.history.configured) {
        historyStatusChip.className = "status-chip hidden";
        historyStatusChip.textContent = "History";
        historyStatusChip.title = "";
      } else {
        let historyClass = "partial";
        let historyText = "History: checking";
        if (state.snapshotMode) {
          historyClass = "snapshot";
          historyText = state.history.available ? "History: included" : "History: not included";
        } else if (state.history.available) {
          historyClass = "ok";
          historyText = "History: on";
        } else if (state.history.checked && !state.history.loading) {
          historyText = "History: off";
        }

        const trackedSlots = state.history.counts?.tracked_slots;
        const metricSamples = state.history.counts?.metric_sample_count;
        const lastCompletedAt = state.history.collector?.last_success_at || state.history.collector?.last_completed_at;
        const detailParts = [];
        if (Number.isInteger(trackedSlots)) {
          detailParts.push(`${trackedSlots} tracked slots`);
        }
        if (Number.isInteger(metricSamples)) {
          detailParts.push(`${metricSamples} samples`);
        }
        if (lastCompletedAt) {
          detailParts.push(`Last run ${formatTimestamp(lastCompletedAt)}`);
        }
        if (!detailParts.length && state.history.detail) {
          detailParts.push(state.history.detail);
        }
        if (!detailParts.length && state.history.loading) {
          detailParts.push("Checking the history service.");
        }

        historyStatusChip.className = `status-chip ${historyClass}`;
        historyStatusChip.textContent = historyText;
        historyStatusChip.title = detailParts.join(" | ");
      }
    }

    lastUpdated.textContent = state.snapshot.last_updated ? formatTimestamp(state.snapshot.last_updated) : "Not read";
    lastUpdated.title = "Shown in your local time zone.";
    renderTimezoneLabel();
    renderSnapshotBanner();
    syncLocation();
  }

  function mappingHealthScope(snapshot, selectedView, liveBays = false) {
    if (selectedView) {
      const slots = (Array.isArray(selectedView.slots) ? selectedView.slots : []).map((slot) => {
        const live = liveBays ? getLiveBackedStorageViewSlot(selectedView, slot) : null;
        const sourceSlot = live || slot;
        const occupancy = slotOccupancy(sourceSlot);
        return {
          slot: slot.slot_index,
          state: sourceSlot.state || ({ present: "matched", empty: "empty" }[occupancy] || "unknown"),
          present: occupancy === "present",
          presence_known: occupancy !== "unknown",
          mapping_source: live ? (live.mapping_source || "unknown") : (slot.source || "unknown"),
        };
      });
      const layoutCount = (Array.isArray(selectedView.slot_layout) ? selectedView.slot_layout : [])
        .flat()
        .filter((slot) => Number.isInteger(slot)).length;
      return {
        label: selectedView.label || selectedView.id || "Selected storage view",
        slots,
        layoutSlotCount: Number(selectedView.slot_count) || layoutCount || slots.length,
        lastUpdated: snapshot?.last_updated || null,
      };
    }
    return {
      label: snapshot?.selected_enclosure_label || "Selected enclosure",
      slots: Array.isArray(snapshot?.slots) ? snapshot.slots : [],
      layoutSlotCount: Number(snapshot?.layout_slot_count) || 0,
      lastUpdated: snapshot?.last_updated || null,
    };
  }

  // Without bays, only the sources can tell an empty system from one that was not read (#2070).
  function unreadDisksText(snapshot) {
    if (snapshot.slots?.length || snapshot.layout_slot_count) return null;
    const failed = Object.values(snapshot.sources || {}).some((source) => source.enabled && !source.ok && !source.required_ok);
    if (!failed && snapshot.platform_context?.topology_complete !== false) return null;
    const place = snapshot.selected_system_platform === "proxmox" && snapshot.selected_enclosure_id ? "node" : "system";
    return `The disks of this ${place} couldn't be read. Warnings below say why.`;
  }

  function summarizeMappingHealth(slots, layoutSlotCount, summary, reported = null, partial = false) {
    let unreported = 0;
    const counts = { matched: 0, empty: 0, unmatched: 0, unverified: 0, unknown: 0 };
    (Array.isArray(slots) ? slots : []).forEach((slot) => {
      const slotState = String(slot?.state || "unknown").toLowerCase();
      // Occupancy decides before the state does: a locate or fault light on a
      // bay nobody read is not a disk, and a bay read as empty holds none (#1218).
      const occupancy = slotOccupancy(slot);
      if (slotState === "unmapped") {
        // A saved assignment whose disk was not found is a disk only when the
        // bay was read as occupied; otherwise nothing was observed.
        if (occupancy === "present") {
          counts.unmatched += 1;
        } else {
          counts.unverified += 1;
        }
      } else if (occupancy === "unknown" || (slotState === "unknown" && occupancy !== "present")) {
        counts.unknown += 1;
      } else if (slotState === "empty" || occupancy === "empty") {
        counts.empty += 1;
      } else {
        counts.matched += 1;
        if (slotState === "unknown" && !reported?.has(slot.slot)) unreported += 1;
      }
    });
    const counted = counts.matched + counts.empty + counts.unmatched + counts.unverified + counts.unknown;
    const total = Math.max(Number(layoutSlotCount) || 0, counted);
    counts.unknown += Math.max(0, total - counted);
    const populated = counts.matched + counts.unmatched;
    let headline;
    if (counts.unmatched > 0) {
      headline = counts.unmatched === 1
        ? "1 disk is not matched to a bay. Click it to assign one."
        : `${counts.unmatched} disks are not matched to a bay. Click them to assign one.`;
    } else if (counts.unverified > 0) {
      headline = counts.unverified === 1
        ? "1 saved bay assignment cannot be verified right now."
        : `${counts.unverified} saved bay assignments cannot be verified right now.`;
    } else if (counts.unknown > 0) {
      headline = `${counts.unknown} bay${counts.unknown === 1 ? " has" : "s have"} an unknown state.`;
    } else if (populated > 0) {
      if (partial) {
        headline = populated === 1 ? "1 disk is in a known bay." : `${populated} disks are in known bays.`;
      } else {
        headline = populated === 1 ? "The only disk is in a known bay." : `All ${populated} disks are in known bays.`;
      }
    } else {
      headline = "No disks are reported in this view.";
    }
    if (partial) headline += " This read was partial, so some disks may be missing.";
    if (unreported) headline += ` Disk health not reported for ${unreported}.`;
    const tone = counts.unmatched > 0 || partial ? "warning" : counts.unverified + counts.unknown + unreported > 0 ? "unknown" : "ok";
    // Disks in other shelves or without a bay are normal. Only a disk that a bay here reports can be missing.
    const extra = summary?.duplicate_disk_view_count || 0;
    const plain = (serial) => String(serial || "").replace(/[^a-z0-9]/gi, "").toLowerCase();
    const shown = new Set((slots || []).map((slot) => plain(slot?.serial)));
    const hidden = new Set((slots || []).flatMap((slot) => slot?.raw_status?.assignment_readings?.serials || [])
      .map(plain).filter((serial) => serial && !shown.has(serial))).size;
    if (summary && (extra || hidden)) {
      const notice = (extra ? `${extra === 1 ? "One disk is" : `${extra} disks are`} shown more than once. ` : "")
        + (hidden ? `${hidden === 1 ? "One disk that a bay reports is" : `${hidden} disks that bays report are`} not shown. ` : "")
        + ((slots || []).some((slot) => slot?.raw_status?.assignment_warning) ? "Check the assignment warnings. " : "");
      return { ...counts, populated, total, headline: (notice + (tone === "ok" ? "" : headline)).trim(), tone: "warning" };
    }
    return { ...counts, populated, total, headline, tone };
  }

  // Bay source codes off TrueNAS: Linux numbers come from the UniFi storage
  // tool, ESXi ones from StorCLI (#1066).
  function platformMappingSourceLabel(source, platform) {
    const key = String(platform || "").toLowerCase();
    const apiCodes = ["api", "api-slot", "api-slot-fallback"];
    if (key === "quantastor" && apiCodes.includes(source)) return "QuantaStor API";
    if (key === "ipmi" && apiCodes.includes(source)) return "BMC";
    if (key === "linux" || key === "esxi") {
      if (source === "api-slot" || source === "api-slot-fallback") {
        return key === "linux" ? "SSH (UniFi storage)" : "SSH (StorCLI)";
      }
      if (source === "api" || source === "ssh") return "enclosure layout + SSH";
      if (source === "device-name") return "enclosure layout + SSH (device name)";
    }
    return null;
  }

  function mappingSourceLabel(source, platform) {
    const labels = {
      api: "TrueNAS API",
      "api-slot": "TrueNAS API",
      "api-slot-fallback": "TrueNAS API",
      ssh: "SSH (enclosure)",
      "ses-slot-map": "SSH (enclosure)",
      "device-name": "SSH (device name)",
      "enclosure-sysfs": "SSH (enclosure driver)",
      "ses-empty": "SSH (empty bay)",
      "device-hint": "device name",
      "serial-hint": "serial number",
      "gptid-hint": "partition ID",
      "sas-address": "SAS address",
      bmc: "BMC",
      "bmc-slot": "BMC",
      "storcli-slot": "SSH (StorCLI)",
      ubntstorage: "SSH (UniFi storage)",
      "system-inventory": "disk list",
      "proxmox-api": "Proxmox VE disk list",
      synthetic_fixture: "demo data",
      hardware_mirror: "hardware mirror",
      manual: "saved assignment",
      import: "imported assignment",
      modeled: "modeled layout",
      inventory_candidate: "inventory match",
      manual_mapping: "saved assignment",
      snapshot_slot: "saved snapshot",
      scale_sg_ses: "SSH (SES)",
      "live-derived-core-demo": "demo data",
      unknown: "unknown",
      empty: "empty bay",
      placeholder: "no disk",
    };
    const key = String(source || "").trim();
    if (!key) {
      return "n/a";
    }
    return platformMappingSourceLabel(key, platform) || labels[key] || key.replaceAll("_", " ");
  }

  function mappingHealthSourceNote(slots, platform) {
    const sources = Array.from(new Set((Array.isArray(slots) ? slots : [])
      .map((slot) => String(slot?.mapping_source || "").trim())
      .filter((source) => source && source !== "unknown" && source !== "empty" && source !== "placeholder")
      .map((source) => mappingSourceLabel(source, platform))));
    return sources.length ? `Bay positions come from: ${sources.join(", ")}.` : "Bay positions: source unknown.";
  }

  function capabilityEntry(capabilities, aliases) {
    if (!capabilities || typeof capabilities !== "object") {
      return null;
    }
    for (const alias of aliases) {
      if (capabilities[alias] && typeof capabilities[alias] === "object") {
        return capabilities[alias];
      }
    }
    return null;
  }

  // Storage views with no bay lights (NVMe carriers, boot devices) say so
  // instead of repeating the enclosure locate card (#950).
  function locateCapabilityForView(capability, view) {
    if (!capability || !view || isLiveStyledStorageView(view)) {
      return capability;
    }
    const slots = Array.isArray(view.slots) ? view.slots : [];
    if (slots.some((slot) => slot?.led_supported)) {
      return capability;
    }
    return { ...capability, status: "unsupported", summary: "This view has no bay lights." };
  }

  // Where the Enclosures count came from; the template keeps the same map.
  function enclosureSourceNote(source) {
    return ({
      truenas: "reported by TrueNAS",
      ssh: "found over SSH",
      truenas_and_ssh: "reported by TrueNAS and found over SSH",
      quantastor: "reported by QuantaStor",
      layout: "from the enclosure layout",
    })[String(source || "")] || "reported by TrueNAS";
  }

  function capabilityStatusLabel(status) {
    return ({
      available: "Available",
      partial: "Some setup needed",
      disabled: "Disabled",
      unavailable: "Unavailable",
      unsupported: "Not supported",
    })[String(status || "").toLowerCase()] || "Unknown";
  }

  function renderCapabilities() {
    if (!capabilitiesPanel || !capabilitiesGrid) {
      return;
    }
    if (!inventoryScopeMatchesSelection()) {
      capabilitiesPanel.classList.add("hidden");
      capabilitiesGrid.replaceChildren();
      return;
    }
    const capabilities = state.snapshot.capabilities || {};
    const selectedView = getSelectedStorageViewRuntime();
    const entries = [
      { label: "Bay layout", aliases: ["physical_slots", "physical_slot_mapping", "bay_layout"] },
      { label: "SMART details", aliases: ["smart_detail", "smart_details", "smart"] },
      { label: "Locate light", aliases: ["identify", "identify_leds", "locate_light", "locate"], perView: true },
    ].map((definition) => {
      const capability = capabilityEntry(capabilities, definition.aliases);
      if (capability && definition.perView && state.writePolicy?.mode === "read_only") {
        return { ...definition, capability: { status: "disabled", summary: "Disabled on this installation" } };
      }
      return {
        ...definition,
        capability: definition.perView ? locateCapabilityForView(capability, selectedView) : capability,
      };
    })
      .filter((entry) => entry.capability);
    capabilitiesPanel.classList.toggle("hidden", entries.length === 0);
    capabilitiesGrid.replaceChildren(...entries.map((entry) => {
      const card = document.createElement("article");
      const status = String(entry.capability.status || "unknown").toLowerCase();
      card.className = "capability-card";
      card.dataset.status = status;
      card.setAttribute("role", "listitem");
      const heading = document.createElement("div");
      heading.className = "capability-card-heading";
      const label = document.createElement("strong");
      label.textContent = entry.label;
      const badge = document.createElement("span");
      badge.className = "capability-status";
      badge.textContent = capabilityStatusLabel(status);
      heading.append(label, badge);
      const summary = document.createElement("p");
      summary.textContent = String(entry.capability.summary || "No support details were reported.");
      card.append(heading, summary);
      return card;
    }));
  }

  function renderSummary() {
    const summary = state.snapshot.summary || {};
    const unreadText = unreadDisksText(state.snapshot);
    summaryDiskCount.textContent = unreadText && !summary.disk_count ? "not read" : String(summary.disk_count ?? 0);
    summaryPoolCount.textContent = String(summary.pool_count ?? 0);
    summaryEnclosureCount.textContent = String(summary.enclosure_count ?? 0);
    if (summaryEnclosureSource) {
      setTextIfChanged(summaryEnclosureSource, enclosureSourceNote(summary.enclosure_source));
    }
    summaryMappedSlotCount.textContent = String(summary.mapped_slot_count ?? 0);
    summaryManualMappingCount.textContent = String(summary.manual_mapping_count ?? 0);
    summarySshSlotHintCount.textContent = String(summary.ssh_slot_hint_count ?? 0);
    const selectedView = getSelectedStorageViewRuntime();
    const read = state.snapshot.platform_context || {};
    const withheld = Boolean(selectedView && state.storageViewsOutdated
      && !(selectedView.slots?.length && selectedView.slots.every((slot) => getLiveBackedStorageViewSlot(selectedView, slot))));
    const healthScope = mappingHealthScope(state.snapshot, selectedView, state.storageViewsOutdated);
    const notRead = withheld ? withheldStorageViewText() : !selectedView && unreadText;
    const health = notRead ? { headline: notRead, tone: "unknown" }
      : summarizeMappingHealth(
        healthScope.slots, healthScope.layoutSlotCount, selectedView ? null : summary,
        // Only what the server itself calls partial. A failed source hides no disk if another one lists them all.
        state.reportedHealth, !selectedView && (read.disk_census === "partial" || read.bays_unread === true),
      );
    if (mappingHealthSummary) {
      const hint = !state.snapshotMode && selectedView && !state.heatmap.enabled && health.headline.includes("health not reported")
        ? " Select a disk or use Heat Map to read SMART." : "";
      setTextIfChanged(mappingHealthSummary, `${healthScope.label}: ${health.headline}${hint}`);
      mappingHealthSummary.dataset.tone = health.tone;
    }
    if (mappingHealthEvidence) {
      setTextIfChanged(mappingHealthEvidence, withheld ? "" : mappingHealthSourceNote(healthScope.slots, currentPlatform()));
    }
    renderCapabilities();
  }

  function renderViewChrome() {
    const profile = buildViewProfile();
    if (headerEyebrow) {
      headerEyebrow.textContent = profile.eyebrow;
    }
    if (headerSummary) {
      headerSummary.textContent = profile.summary;
    }
    if (enclosurePanelTitle) {
      enclosurePanelTitle.textContent = profile.enclosureTitle;
    }
    renderEnclosureAliasEditor();
    if (enclosureEdgeLabel) {
      enclosureEdgeLabel.textContent = profile.edgeLabel;
    }
    if (chassisShell) {
      chassisShell.dataset.faceStyle = profile.faceStyle;
      chassisShell.dataset.latchEdge = profile.latchEdge;
      // Only a face that draws this variant's decoration carries the marker
      // the per-model styles key on.
      const unifiFace = unifiFaceVariantSpec(profile);
      if (unifiFace) {
        chassisShell.dataset.faceVariant = unifiFace.variant;
        chassisShell.dataset.faceFamily = unifiFace.family || "unvr";
      } else {
        delete chassisShell.dataset.faceVariant;
        delete chassisShell.dataset.faceFamily;
      }
    }
    applyChassisDriveScale(profile);
    if (secondaryContextTitle) {
      secondaryContextTitle.textContent = currentPlatform() === "quantastor" ? "HA Context" : "Multipath Presentation";
    }
  }

  function renderPlatformDetailsEntryGrid(entries) {
    if (!Array.isArray(entries) || !entries.length) {
      return "";
    }
    return `
      <div class="platform-details-entry-grid">
        ${entries.map((entry) => kvRow(entry.label, entry.value, Boolean(entry.copyable))).join("")}
      </div>
    `;
  }

  function renderPlatformDetailsGroup(group) {
    const entries = Array.isArray(group?.entries) ? group.entries.filter(Boolean) : [];
    if (!entries.length) {
      return "";
    }
    return `
      <article class="platform-details-group-card">
        <div class="platform-details-group-head">
          <div class="platform-details-group-title">${escapeHtml(group.title || "Details")}</div>
          ${group.summary ? `<div class="platform-details-group-summary">${escapeHtml(group.summary)}</div>` : ""}
        </div>
        ${renderPlatformDetailsEntryGrid(entries)}
      </article>
    `;
  }

  function renderPlatformDetailsSection(section) {
    const entries = Array.isArray(section?.entries) ? section.entries.filter(Boolean) : [];
    const groups = Array.isArray(section?.groups) ? section.groups.filter(Boolean) : [];
    if (!entries.length && !groups.length) {
      return "";
    }
    const isOpen = Boolean(state.platformDetails.expandedSections[section.id]);
    return `
      <section class="platform-details-section${isOpen ? " is-open" : ""}">
        <button
          class="platform-details-toggle"
          type="button"
          data-platform-details-section-toggle="${escapeHtml(section.id)}"
          aria-expanded="${isOpen ? "true" : "false"}"
        >
          <span class="platform-details-chevron">▸</span>
          <span class="platform-details-toggle-text">
            <span class="platform-details-section-title">${escapeHtml(section.title || "Section")}</span>
            ${section.summary ? `<span class="platform-details-section-summary">(${escapeHtml(section.summary)})</span>` : ""}
          </span>
        </button>
        <div class="platform-details-body${isOpen ? "" : " hidden"}">
          ${renderPlatformDetailsEntryGrid(entries)}
          ${groups.length ? `<div class="platform-details-group-grid">${groups.map((group) => renderPlatformDetailsGroup(group)).join("")}</div>` : ""}
        </div>
      </section>
    `;
  }

  function renderPlatformDetails() {
    if (!platformDetailsToggleButton || !platformDetailsPanel || !platformDetailsSections) {
      return;
    }

    const details = currentPlatformDetails();
    if (!details) {
      state.platformDetails.open = false;
      state.platformDetails.expandedSections = {};
      platformDetailsToggleButton.classList.add("hidden");
      platformDetailsToggleButton.setAttribute("aria-expanded", "false");
      platformDetailsToggleButton.textContent = "Platform Details";
      platformDetailsPanel.classList.add("hidden");
      platformDetailsSections.innerHTML = "";
      return;
    }

    const validSectionIds = new Set(details.sections.map((section) => section.id).filter(Boolean));
    Object.keys(state.platformDetails.expandedSections).forEach((sectionId) => {
      if (!validSectionIds.has(sectionId)) {
        delete state.platformDetails.expandedSections[sectionId];
      }
    });

    platformDetailsToggleButton.classList.remove("hidden");
    platformDetailsToggleButton.textContent = state.platformDetails.open ? "Hide Platform Details" : "Platform Details";
    platformDetailsToggleButton.setAttribute("aria-expanded", state.platformDetails.open ? "true" : "false");
    platformDetailsTitle.textContent = details.title || "Platform Details";
    platformDetailsSummary.textContent = details.summary || "";

    if (!state.platformDetails.open) {
      platformDetailsPanel.classList.add("hidden");
      platformDetailsSections.innerHTML = "";
      return;
    }

    platformDetailsPanel.classList.remove("hidden");
    platformDetailsSections.innerHTML = details.sections.map((section) => renderPlatformDetailsSection(section)).join("");
    platformDetailsSections.querySelectorAll("[data-platform-details-section-toggle]").forEach((button) => {
      button.addEventListener("click", () => {
        const sectionId = button.dataset.platformDetailsSectionToggle;
        if (!sectionId) {
          return;
        }
        state.platformDetails.expandedSections[sectionId] = !state.platformDetails.expandedSections[sectionId];
        renderPlatformDetails();
      });
    });
    wireCopyButtons(platformDetailsSections);
  }

  function ensureRefreshIntervalOption() {
    if (!refreshIntervalSelect) {
      return;
    }
    const wanted = String(state.refreshIntervalSeconds);
    const options = Array.from(refreshIntervalSelect.options || []);
    if (options.some((option) => option.value === wanted)) {
      return;
    }
    const option = document.createElement("option");
    option.value = wanted;
    option.textContent = `${formatRefreshInterval(state.refreshIntervalSeconds)} (server default)`;
    const nextOption = options.find((candidate) => Number(candidate.value) > state.refreshIntervalSeconds) || null;
    refreshIntervalSelect.insertBefore(option, nextOption);
  }

  function renderRefreshControls() {
    autoRefreshToggle.checked = state.autoRefresh;
    ensureRefreshIntervalOption();
    refreshIntervalSelect.value = String(state.refreshIntervalSeconds);
    refreshButton.disabled = state.snapshotMode;
    autoRefreshToggle.disabled = state.snapshotMode;
    refreshIntervalSelect.disabled = state.snapshotMode || !state.autoRefresh;
    // A saved copy cannot refresh, so the controls are hidden rather than left greyed out.
    for (const control of [refreshButton, autoRefreshField, refreshIntervalField, inventoryEvidenceDisclosure]) {
      control?.classList?.toggle("hidden", state.snapshotMode);
    }
    renderTimingSurfaces();
    ensureTimingTick();
  }

  function formatTimingDuration(seconds) {
    const rounded = Math.max(0, Math.ceil(Number(seconds) || 0));
    if (rounded < 60) {
      return `${rounded}s`;
    }
    const minutes = Math.floor(rounded / 60);
    const remainingSeconds = rounded % 60;
    if (minutes < 60) {
      return remainingSeconds ? `${minutes}m ${remainingSeconds}s` : `${minutes}m`;
    }
    const hours = Math.floor(minutes / 60);
    const remainingMinutes = minutes % 60;
    return remainingMinutes ? `${hours}h ${remainingMinutes}m` : `${hours}h`;
  }

  function parseTimestampMs(value) {
    const parsed = Date.parse(value || "");
    return Number.isFinite(parsed) ? parsed : 0;
  }

  function latestSmartCacheRequestedAt() {
    return Object.values(state.smartSummaries || {}).reduce((latest, entry) => {
      if (!entry?.data || entry.transient) {
        return latest;
      }
      const requestedAt = Number(entry.requestedAt) || 0;
      return Math.max(latest, requestedAt);
    }, 0);
  }

  function cacheCountdownParts(startMs, ttlSeconds) {
    const ttlMs = Math.max(0, Number(ttlSeconds) || 0) * 1000;
    if (!startMs || ttlMs <= 0) {
      return { remainingMs: 0, percent: 0, expired: true, label: "pending" };
    }
    const remainingMs = Math.max(0, startMs + ttlMs - Date.now());
    const percent = Math.max(0, Math.min(1, remainingMs / ttlMs));
    return {
      remainingMs,
      percent,
      expired: remainingMs <= 0,
      label: remainingMs > 0 ? formatTimingDuration(remainingMs / 1000) : "expired",
    };
  }

  function cacheTimingDefinitions() {
    const snapshotStartMs = parseTimestampMs(state.snapshot?.last_updated);
    const smartStartMs = latestSmartCacheRequestedAt();
    return [
      {
        key: "snapshot",
        label: "Snapshot",
        ttlSeconds: SNAPSHOT_CACHE_TTL_SECONDS,
        startMs: parseTimestampMs(state.snapshot?.generated_at),
        title: "Time left before the inventory shown here is considered stale.",
      },
      {
        key: "sources",
        label: "Sources",
        ttlSeconds: SOURCE_BUNDLE_CACHE_TTL_SECONDS,
        startMs: snapshotStartMs,
        title: "Time left before TrueNAS, SSH, and BMC answers are read again.",
      },
      {
        key: "smart",
        label: "SMART",
        ttlSeconds: SMART_CACHE_TTL_SECONDS,
        startMs: smartStartMs,
        title: smartStartMs
          ? "Time left before SMART details are read again."
          : "Starts counting once SMART details have loaded.",
      },
      {
        key: "ses",
        label: "Enclosure paths",
        ttlSeconds: SG_SES_DEVICE_CACHE_TTL_SECONDS,
        startMs: snapshotStartMs,
        title: "Time left before enclosure device paths are discovered again.",
      },
    ];
  }

  function setTextIfChanged(node, text) {
    if (node && node.textContent !== text) {
      node.textContent = text;
    }
  }

  function selectOptionGroupLabel(option) {
    const parent = option?.parentNode;
    return parent && parent.tagName === "OPTGROUP" ? (parent.label || "") : "";
  }

  function setSelectOptionsIfChanged(select, optionsHtml, intendedValue = null) {
    if (!select || select.innerHTML === optionsHtml) {
      return false;
    }
    const comparisonSelect = select.ownerDocument?.createElement?.("select")
      || (typeof document !== "undefined" ? document.createElement("select") : null);
    if (comparisonSelect && select.options) {
      comparisonSelect.innerHTML = optionsHtml;
      const currentOptions = Array.from(select.options);
      const desiredOptions = Array.from(comparisonSelect.options);
      // `selected` is not compared: the option HTML has no `selected`, so the
      // detached select picks its first option and would always differ. The
      // selection rides on `intendedValue`.
      const optionsMatch = currentOptions.length === desiredOptions.length
        && currentOptions.every((option, index) => {
          const desired = desiredOptions[index];
          return option.value === desired.value
            && option.text === desired.text
            && option.disabled === desired.disabled
            && selectOptionGroupLabel(option) === selectOptionGroupLabel(desired);
        });
      if (optionsMatch) {
        return false;
      }
    }
    const previousValue = select.value;
    select.innerHTML = optionsHtml;
    const preservedValue = typeof intendedValue === "string" && intendedValue
      ? intendedValue
      : previousValue;
    if (preservedValue
      && select.value !== preservedValue
      && Array.from(select.options || []).some((option) => option.value === preservedValue)) {
      select.value = preservedValue;
    }
    return true;
  }

  function setBarWidthIfChanged(node, percent) {
    const width = `${Math.round(Math.max(0, Math.min(1, Number(percent) || 0)) * 100)}%`;
    if (node && node.style.width !== width) {
      node.style.width = width;
    }
  }

  function renderCacheTimingChips() {
    if (!cacheTimingChips) {
      return;
    }
    // Cache countdowns are a tuning aid, so they only show with the UI Timing panel.
    const showChips = !state.snapshotMode && Boolean(state.uiPerf?.enabled);
    cacheTimingChips.classList.toggle("hidden", !showChips);
    if (!showChips) {
      if (cacheTimingChips.childElementCount) {
        cacheTimingChips.innerHTML = "";
      }
      return;
    }
    const definitions = cacheTimingDefinitions();
    const existingKeys = Array.from(cacheTimingChips.querySelectorAll("[data-cache-timing-key]"))
      .map((chip) => chip.dataset.cacheTimingKey);
    const structureChanged =
      existingKeys.length !== definitions.length ||
      definitions.some((item, index) => existingKeys[index] !== item.key);
    if (structureChanged) {
      // Chips are keyed by cache kind, so the structure only changes on first render;
      // every later tick updates the countdown text, bar, and expired class in place
      // instead of tearing the DOM down each second.
      cacheTimingChips.innerHTML = definitions
        .map((item) => `
          <div class="cache-timing-chip" data-cache-timing-key="${escapeHtml(item.key)}" title="${escapeHtml(item.title)}">
            <span class="cache-timing-chip-label">${escapeHtml(item.label)}</span>
            <span class="cache-timing-chip-value"></span>
            <span class="cache-timing-chip-bar" aria-hidden="true">
              <span style="width: 0%"></span>
            </span>
          </div>
        `)
        .join("");
    }
    definitions.forEach((item) => {
      const chip = cacheTimingChips.querySelector(`[data-cache-timing-key="${item.key}"]`);
      if (!chip) {
        return;
      }
      const countdown = cacheCountdownParts(item.startMs, item.ttlSeconds);
      if (chip.title !== item.title) {
        chip.title = item.title;
      }
      chip.classList.toggle("is-expired", countdown.expired);
      setTextIfChanged(chip.querySelector(".cache-timing-chip-value"), countdown.label);
      setBarWidthIfChanged(chip.querySelector(".cache-timing-chip-bar > span"), countdown.percent);
    });
  }

  function renderRefreshTiming() {
    if (!refreshTimingStrip || !refreshCountdownLabel || !refreshCountdownBar) {
      return;
    }
    refreshTimingStrip.classList.toggle("hidden", state.snapshotMode);
    if (state.snapshotMode) {
      return;
    }
    if (state.refreshesInFlight > 0) {
      setTextIfChanged(refreshCountdownLabel, "Refreshing...");
      setBarWidthIfChanged(refreshCountdownBar, 1);
      return;
    }
    if (!state.autoRefresh) {
      setTextIfChanged(refreshCountdownLabel, "Auto refresh off");
      setBarWidthIfChanged(refreshCountdownBar, 0);
      return;
    }
    const pauseReason = autoRefreshPauseReason();
    if (pauseReason === "hidden") {
      setTextIfChanged(refreshCountdownLabel, "Auto refresh paused while this tab is hidden");
      setBarWidthIfChanged(refreshCountdownBar, 0);
      return;
    }
    if (pauseReason === "mapping") {
      setTextIfChanged(refreshCountdownLabel, "Auto refresh paused while you edit");
      setBarWidthIfChanged(refreshCountdownBar, 0);
      return;
    }
    if (!state.timerDueAt || !state.timerDelayMs) {
      setTextIfChanged(refreshCountdownLabel, `Next refresh: ${formatRefreshInterval(state.refreshIntervalSeconds)}`);
      setBarWidthIfChanged(refreshCountdownBar, 0);
      return;
    }
    const remainingMs = Math.max(0, state.timerDueAt - Date.now());
    const progress = Math.max(0, Math.min(1, remainingMs / state.timerDelayMs));
    setTextIfChanged(refreshCountdownLabel, `Next refresh in ${formatTimingDuration(remainingMs / 1000)}`);
    setBarWidthIfChanged(refreshCountdownBar, progress);
  }

  function renderTimingSurfaces() {
    renderRefreshTiming();
    renderCacheTimingChips();
  }

  // The 1 Hz tick runs only while a scheduled refresh or UI Timing cache chip
  // counts down (#461); static labels render on state change.
  function timingTickNeeded() {
    if (state.snapshotMode) {
      return false;
    }
    if (state.uiPerf?.enabled) {
      return true;
    }
    return Boolean(state.autoRefresh && state.timerDueAt && state.timerDelayMs);
  }

  function stopTimingTick() {
    if (state.timingTickId) {
      window.clearInterval(state.timingTickId);
      state.timingTickId = null;
    }
  }

  function timingTick() {
    if (typeof document !== "undefined" && document.hidden) {
      // Countdowns are re-rendered on visibilitychange; skip DOM work for hidden tabs.
      return;
    }
    renderTimingSurfaces();
    if (!timingTickNeeded()) {
      stopTimingTick();
    }
  }

  function ensureTimingTick() {
    if (state.snapshotMode) {
      return;
    }
    if (!state.timingVisibilityListenerBound && typeof document !== "undefined") {
      document.addEventListener("visibilitychange", handleAutoRefreshVisibilityChange);
      state.timingVisibilityListenerBound = true;
    }
    if (state.timingTickId || !timingTickNeeded()) {
      return;
    }
    state.timingTickId = window.setInterval(timingTick, 1000);
  }

  // A saved copy shows a selector that cannot change as plain text instead of
  // a disabled control (#439). Live pages keep the disabled select.
  // A name too long for the select ends in an ellipsis; the title keeps the
  // full selected name readable on hover.
  function syncSelectTitle(select) {
    if (!select) {
      return;
    }
    const selectedOption = select.options?.[select.selectedIndex];
    select.title = (selectedOption?.textContent || "").trim();
  }

  function showSelectAsTextInSnapshot(select, staticText) {
    if (!select || !staticText) {
      return;
    }
    const asText = Boolean(state.snapshotMode && select.disabled);
    const selectedOption = select.options?.[select.selectedIndex];
    setTextIfChanged(staticText, asText ? (selectedOption?.textContent || "").trim() : "");
    select.classList.toggle("hidden", asText);
    staticText.classList.toggle("hidden", !asText);
  }

  function orderedMainSelectorEntries(enclosures, storageViews, effectiveOrder = []) {
    const entries = [
      ...enclosures.map((item) => ({ key: `enclosure:${item.id}`, kind: "enclosure", item })),
      ...storageViews.map((item) => ({ key: `view:${item.id}`, kind: "view", item })),
    ];
    const byKey = new Map(entries.map((entry) => [entry.key, entry]));
    const ordered = [];
    const added = new Set();
    effectiveOrder.forEach((key) => {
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

  function showOfflineSystem(id) {
    const packet = demoSystems?.get(id);
    if (!packet || state.selectedSystemId === id) return;
    invalidateSmartRequests();
    resetHeatmapHistoryCache();
    resetSasFabricData();
    state.sasFabric.open = false;
    state.sasFabric.data = packet.preloadedSasFabric || null;
    state.selectionEpoch = (state.selectionEpoch || 0) + 1;
    state.selectedSlot = null;
    state.hoveredSlot = null;
    state.selectedStorageViewRuntimeId = "";
    state.storageViewsRuntime = packet.storageViewsRuntime;
    state.smartSummaries = {};
    state.preloadedSnapshotsByEnclosure = packet.preloadedSnapshotsByEnclosure;
    state.preloadedSmartSummariesBySlot = packet.preloadedSmartSummariesBySlot || {};
    state.preloadedSnapshotSmartSummaries = packet.preloadedSnapshotSmartSummaries;
    state.preloadedStorageViewSmartSummaries = packet.preloadedStorageViewSmartSummaries;
    state.history.panelOpen = false;
    state.history.panelRequestToken += 1;
    state.history.slotCache = packet.preloadedHistoryBySlot;
    state.history.counts = packet.preloadedHistorySummary.counts;
    state.history.collector = packet.preloadedHistorySummary.collector;
    applySnapshot(cloneJsonValue(packet.snapshot));
    renderAll();
  }

  function renderSelectors() {
    const systems = state.snapshot.systems || [];
    const enclosures = state.snapshot.enclosures || [];
    const hasPreloadedLiveSnapshots = state.snapshotMode && Object.keys(state.preloadedSnapshotsByEnclosure || {}).length > 0;
    const visibleEnclosures = state.snapshotMode
      ? enclosures.filter((enclosure) => (
          hasPreloadedLiveSnapshots
            ? hasPreloadedSnapshotForEnclosureId(enclosure.id)
            : enclosure.id === currentLiveEnclosureId()
        ))
      : enclosures;
    const storageViews = getMainUiStorageViewRuntimeOptions();
    const snapshotNavigationAvailable = state.snapshotMode && (visibleEnclosures.length + storageViews.length > 1);

    if (systemSelect) {
      const systemOptions = systems
        .map((system) => {
          const selected = system.id === state.selectedSystemId ? " selected" : "";
          return `<option value="${escapeHtml(system.id)}"${selected}>${escapeHtml(system.label)}</option>`;
        })
        .join("");
      setSelectOptionsIfChanged(systemSelect, systemOptions, state.selectedSystemId || "");
      if (state.selectedSystemId) {
        systemSelect.value = state.selectedSystemId;
      }
      systemSelect.disabled = (state.snapshotMode && !demoSystems) || systems.length <= 1;
      syncSelectTitle(systemSelect);
      showSelectAsTextInSnapshot(systemSelect, systemSelectStatic);
    }

    if (enclosureSelect) {
      let enclosureOptionsHtml;
      if (!visibleEnclosures.length && !storageViews.length) {
        enclosureOptionsHtml = '<option value="">No enclosures found</option>';
      } else {
        enclosureOptionsHtml = orderedMainSelectorEntries(
          visibleEnclosures,
          storageViews,
          Array.isArray(state.storageViewsRuntime?.view_order) ? state.storageViewsRuntime.view_order : [],
        ).map((entry) => {
          if (entry.kind === "view") {
            const disabled = state.storageViewsOutdated || state.storageViewsRuntimeLoading || state.storageViewsRuntimeError;
            return `<option value="view:${escapeHtml(entry.item.id)}"${disabled ? " disabled" : ""}>${escapeHtml(selectorLabelForStorageViewOption(entry.item))}${disabled ? " (previous)" : ""}</option>`;
          }
          return `<option value="enclosure:${escapeHtml(entry.item.id)}">${escapeHtml(selectorLabelForEnclosureOption(entry.item))}</option>`;
        }).join("");
      }
      const selectedValue = state.selectedStorageViewRuntimeId
        ? `view:${state.selectedStorageViewRuntimeId}`
        : (currentLiveEnclosureId() ? `enclosure:${currentLiveEnclosureId()}` : "");
      setSelectOptionsIfChanged(enclosureSelect, enclosureOptionsHtml, selectedValue);
      if (selectedValue) {
        enclosureSelect.value = selectedValue;
      } else if (!enclosureSelect.value && enclosureSelect.options.length) {
        enclosureSelect.selectedIndex = 0;
      }
      enclosureSelect.disabled = (state.snapshotMode && !snapshotNavigationAvailable) || (visibleEnclosures.length + storageViews.length) <= 1;
      syncSelectTitle(enclosureSelect);
      showSelectAsTextInSnapshot(enclosureSelect, enclosureSelectStatic);
    }
    updateSasFabricViewLink();
  }

  function renderAll() {
    renderViewChrome();
    renderPlatformDetails();
    renderSasFabric();
    renderGrid();
    renderDetail();
    renderWarnings();
    renderStatus();
    renderDiskInventorySyncControls();
    renderSummary();
    renderRefreshControls();
    renderSelectors();
    renderMappingImportControl();
    renderStorageViewRuntimeStatus();
  }

  function scrollInitiallySelectedBayIntoView() {
    if (!state.pendingInitialScroll || !Number.isInteger(state.selectedSlot)) {
      return false;
    }
    const selectedTile = grid?.querySelector?.(".slot-tile.selected[data-slot]") || null;
    if (!selectedTile) {
      return false;
    }
    state.pendingInitialScroll = false;
    scrollTileIntoShell(chassisShell, selectedTile);
    const rect = selectedTile.getBoundingClientRect?.();
    const viewHeight = typeof window !== "undefined" ? window.innerHeight : 0;
    if (!rect || !viewHeight || rect.top < 0 || rect.bottom > viewHeight) {
      selectedTile.scrollIntoView?.({ block: "center", inline: "nearest" });
    }
    return true;
  }

  // `sasFabricSlot` is a physical bay; by default the selected slot's bay.
  function selectSlot(slotNumber, { sasFabricSlot } = {}) {
    if (!inventoryScopeMatchesSelection() || (state.selectedStorageViewRuntimeId
      && (state.storageViewsRuntimeLoading || state.storageViewsRuntimeError))) return false;
    if (state.selectedSlot !== slotNumber && !confirmMappingDraftDiscard()) {
      return false;
    }
    state.pendingInitialScroll = false;
    if (state.selectedSlot !== slotNumber) state.selectionEpoch = (state.selectionEpoch || 0) + 1;
    state.selectedSlot = slotNumber;
    state.history.panelError = null;
    syncSasFabricTraceToSlot(sasFabricSlot === undefined ? sasFabricBayForViewSlot(slotNumber) : sasFabricSlot);
    refreshGridSelectionState({ scrollSelected: true });
    renderSasFabric();
    renderDetail();
    return true;
  }

  function clearSelectedSlot() {
    if (state.selectedSlot !== null && !confirmMappingDraftDiscard()) {
      return false;
    }
    state.pendingInitialScroll = false;
    if (state.selectedSlot !== null) state.selectionEpoch = (state.selectionEpoch || 0) + 1;
    state.selectedSlot = null;
    state.history.panelError = null;
    clearSasFabricBaySelection();
    refreshGridSelectionState();
    renderSasFabric();
    renderDetail();
    return true;
  }

  async function fetchJson(url, options = {}) {
    const { readUiAuth = false, smartPickup = null, ...requestOptions } = options;
    const headers = { "Content-Type": "application/json", ...(requestOptions.headers || {}) };
    const requestHeaders = readUiAuth ? readUiAuthenticatedHeaders(url, headers) : headers;
    const { response, body: payload } = await globalThis.fetchPage(url, {
      ...requestOptions,
      headers: requestHeaders,
    }, { write: readUiAuth && ["POST", "DELETE"].includes(requestOptions.method) });
    if (!response.ok || payload?.ok === false) {
      const failure = new Error(payload?.detail || `Request failed with ${response.status}`);
      failure.status = response.status;
      failure.detail = payload?.detail ?? null;
      failure.code = typeof payload?.error === "string" ? payload.error : null;
      // Lets a read retry a "still refreshing" answer after its Retry-After (#1144).
      const retryAfter = response.headers?.get?.("Retry-After");
      failure.retryAfterSeconds = /^\s*\d+\s*$/.test(retryAfter ?? "") ? Number(retryAfter) : null;
      throw failure;
    }
    globalThis.noteServerTime?.(response.headers?.get?.("X-Server-Time"));
    if (!headers["Smart-Pickup"] && /\/slots\/(?:\d+\/smart|smart-batch)(?:\?|$)/.test(url) && globalThis.AppSmartFormatters?.collectSmart) {
      return AppSmartFormatters.collectSmart(payload, (signal) => fetchJson(url, { ...requestOptions, readUiAuth, signal, headers: { ...headers, "Smart-Pickup": "true" } }), requestOptions.signal, smartPickup);
    }
    return payload;
  }

  function retryAfterSecondsFrom(response) {
    const value = response?.headers?.get?.("Retry-After");
    if (value === null || value === undefined || !/^\s*\d+\s*$/.test(String(value))) return null;
    return Number(value);
  }

  // A read answered by a retryable 503 (503 with Retry-After, such as "The
  // inventory is still refreshing", #1144) is tried again after the server's
  // Retry-After, a bounded number of times, instead of ending in an error.
  // Never used for writes, identify lights or forced refreshes.
  function busyReadRetryDelayMs(error) {
    if (error?.status !== 503 || !Number.isFinite(error?.retryAfterSeconds)) return null;
    return Math.min(Math.max(error.retryAfterSeconds * 1000, 1000), BUSY_READ_RETRY_MAX_DELAY_MS);
  }

  // Explicit export retries must not run earlier than the server's Retry-After.
  function snapshotExportRetryDelayMs(error) {
    if (busyReadRetryDelayMs(error) === null) return null;
    return Math.max(1000, error.retryAfterSeconds * 1000);
  }

  function busyReadRetryMessage(attempt, delayMs) {
    return `The inventory is still refreshing. Trying again in ${Math.round(delayMs / 1000)} s (retry ${attempt} of ${BUSY_READ_RETRY_LIMIT}).`;
  }

  function waitMs(delayMs) {
    return new Promise((resolve) => window.setTimeout(resolve, delayMs));
  }

  async function retryBusyRead(read, options = {}) {
    const isCurrent = options.isCurrent || (() => true);
    const onRetry = options.onRetry || null;
    const wait = options.wait || waitMs;
    const limit = options.limit ?? BUSY_READ_RETRY_LIMIT;
    for (let attempt = 1; ; attempt += 1) {
      try {
        return await read();
      } catch (error) {
        const delayMs = busyReadRetryDelayMs(error);
        if (delayMs === null || attempt > limit || !isCurrent()) throw error;
        if (onRetry) onRetry(attempt, delayMs, error);
        await wait(delayMs);
        // A superseded read ends with its last error; callers ignore it.
        if (!isCurrent()) throw error;
      }
    }
  }

  async function sendScopedRequest(url, options = {}, queryParams = null) {
    return fetchJson(buildScopedUrl(url, queryParams), options);
  }

  function applyStorageViewRuntime(payload) {
    // A withheld slot had no bay trace. Pick its default again with the new view.
    const hadViewBay = state.selectedStorageViewRuntimeId && (selectedSasFabricTrace()?.kind === "bay"
      || (state.storageViewsOutdated && !selectedSasFabricTrace() && !selectedSasFabricNode()));
    state.storageViewsRuntime = payload || {
      system_id: state.selectedSystemId || state.snapshot.selected_system_id || null,
      system_label: state.snapshot.selected_system_label || state.selectedSystemId || null,
      views: [],
    };
    // A saved view does not own live requests. Drop obsolete keys (including
    // their in-flight owners), but leave the live SMART batch running.
    state.storageViewsOutdated = false;
    state.storageViewsRuntimeLoading = false;
    pruneSmartSummaryCache();
    dropMissingSelection();
    ensureStorageViewRuntimeSelection();
    // The old bay can still exist in the fabric after the selected view slot
    // moves or loses its mapping. Keep explicit path and node picks independent.
    if (hadViewBay) state.sasFabric.selectedTraceId = defaultSasFabricTraceId();
  }

  async function fetchStorageViewRuntime(force = false, quiet = true, checking = false, setStatus = readStatus(checking)) {
    if (state.snapshotMode || state.mappingReadback) {
      return;
    }
    const requestToken = ++state.storageViewsRuntimeRequestToken;
    const scope = currentUiScopeKey();
    const selectedViewAtStart = state.selectedStorageViewRuntimeId;
    const replacingBays = state.storageViewsOutdated;
    const isCurrent = () => requestToken === state.storageViewsRuntimeRequestToken && scope === currentUiScopeKey();
    try {
      state.storageViewsRuntimeLoading = true;
      renderSelectors();
      renderStorageViewRuntimeStatus();
      const params = buildSelectionParams();
      params.set("force", force ? "true" : "false");
      const readStorageViews = () => fetchJson(`/api/storage-views?${params.toString()}`);
      // Only a non-forced load is retried after "still refreshing" (#1144);
      // a forced one joins the running refresh and is never sent twice.
      const payload = force || checking
        ? await readStorageViews()
        : await retryBusyRead(readStorageViews, {
          isCurrent,
          onRetry: (attempt, delayMs) => {
            if (!quiet) setStatus(`Loading storage views... ${busyReadRetryMessage(attempt, delayMs)}`);
          },
        });
      if (!isCurrent()) {
        return;
      }
      if (payload.system_id !== state.selectedSystemId) throw new Error("Storage view response did not match the selected system.");
      state.storageViewsRuntimeError = null;
      const applyDefaultSelection = state.pendingDefaultSelection;
      applyStorageViewRuntime(payload);
      if (applyDefaultSelection) {
        state.pendingDefaultSelection = false;
        const defaultSelection = String(payload.default_selection || "");
        if (defaultSelection.startsWith("view:")) {
          const defaultViewId = defaultSelection.slice("view:".length);
          if (getMainUiStorageViewRuntimeOptions().some((view) => view.id === defaultViewId)) {
            state.selectedStorageViewRuntimeId = defaultViewId;
            state.selectedSlot = null;
            syncLocation();
          }
        } else if (defaultSelection.startsWith("enclosure:")) {
          const defaultEnclosureId = defaultSelection.slice("enclosure:".length);
          if (defaultEnclosureId && defaultEnclosureId !== currentLiveEnclosureId()) {
            state.selectedEnclosureId = defaultEnclosureId;
            syncLocation();
            await refreshSnapshot(false, "opening-view");
            return;
          }
          syncLocation();
        }
      }
      if (!quiet) {
        setStatus(`Loaded ${Array.isArray(payload.views) ? payload.views.length : 0} storage view${Array.isArray(payload.views) && payload.views.length === 1 ? "" : "s"} for ${payload.system_label || payload.system_id || "the selected system"}.`);
      }
    } catch (error) {
      if (!isCurrent()) {
        return;
      }
      if (force && error.unknown) {
        setStatus(error.message, "warning");
        return fetchStorageViewRuntime(false, true, true);
      }
      state.storageViewsRuntimeError = error.message || String(error);
      if (checking) return;
      // The note beside the grid names this failure. Keep a refusal or light warning on the status line.
      if (!replacingBays || !["error", "warning"].includes(statusText.dataset.tone)) {
        const detail = String(state.storageViewsRuntimeError).trim().replace(/\.+$/, "");
        setStatus(`Storage view refresh failed: ${detail}${/[!?]$/.test(detail) ? "" : "."} Retry storage views.`, "error");
      }
    } finally {
      if (isCurrent()) {
        state.storageViewsRuntimeLoading = false;
        if (selectedViewAtStart || state.selectedStorageViewRuntimeId) {
          renderAll();
          if (typeof scrollInitiallySelectedBayIntoView === "function") scrollInitiallySelectedBayIntoView();
        } else renderSelectors();
        if (replacingBays && !state.storageViewsOutdated && state.selectedStorageViewRuntimeId) ensureHeatmapData();
        else if (!state.storageViewsRuntimeError && state.selectedStorageViewRuntimeId) ensureHeatmapSmart();
        renderStorageViewRuntimeStatus();
      }
    }
  }

  function resolveDownloadFilename(response, fallbackName) {
    const contentDisposition = response.headers.get("Content-Disposition") || "";
    const match = contentDisposition.match(/filename="([^"]+)"/i);
    return match?.[1] || fallbackName;
  }

  async function exportEnclosureSnapshot() {
    if (state.snapshotMode) {
      setStatus("This view is already an offline snapshot export.", "error");
      return;
    }
    if (state.export.running) {
      return;
    }
    const scopeKey = currentUiScopeKey();
    const dialogGeneration = state.export.dialogGeneration || 0;
    const sameDialog = () => dialogGeneration === (state.export.dialogGeneration || 0);
    const requestBody = JSON.stringify(snapshotExportRequestPayload());
    const retryAtMs = state.export.downloadRetryAtMs || 0;
    const controller = new AbortController();
    state.export.downloadController = controller;
    try {
      state.export.running = true;
      syncSnapshotExportDialog();
      if (exportSnapshotConfirm) {
        exportSnapshotConfirm.disabled = true;
      }
      const delayMs = Math.max(0, retryAtMs - Date.now());
      if (delayMs) {
        setStatus(`The inventory is still refreshing. Trying the download again in ${Math.ceil(delayMs / 1000)} s.`);
        await waitMs(delayMs);
        if (!sameDialog()) return;
        if ((exportSnapshotDialog && !exportSnapshotDialog.open) || scopeKey !== currentUiScopeKey()
            || requestBody !== JSON.stringify(snapshotExportRequestPayload())) {
          state.export.downloadRetryAtMs = 0;
          setStatus("Download retry cancelled.");
          return;
        }
      }
      state.export.downloadRetryAtMs = 0;
      setStatus("Preparing the offline copy...");
      const { response, body: blob } = await globalThis.fetchPage(buildScopedUrl("/api/export/enclosure-snapshot"), {
        method: "POST",
        signal: controller.signal,
        headers: { "Content-Type": "application/json" },
        body: requestBody,
      }, { download: true });
      if (!response.ok) {
        const failure = new Error(blob?.detail || `Request failed with ${response.status}`);
        failure.status = response.status;
        failure.retryAfterSeconds = retryAfterSecondsFrom(response);
        throw failure;
      }
      if (!sameDialog() || scopeKey !== currentUiScopeKey()) return;
      const objectUrl = window.URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = objectUrl;
      anchor.download = resolveDownloadFilename(response, `jbod-snapshot-${formatScopeLabel()}.html`);
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      window.URL.revokeObjectURL(objectUrl);
      state.export.running = false;
      closeSnapshotExportDialog();
      const packaging = (response.headers.get("X-Export-Packaging") || "html").toUpperCase();
      const redactionMode = response.headers.get("X-Export-Redaction") || "none";
      const redaction = redactionMode === "partial" ? "partially redacted " : "";
      const sizeLabel = formatArtifactSize(response.headers.get("X-Export-Size-Bytes"));
      setStatus(`Exported ${redaction}${packaging} snapshot (${sizeLabel}).`);
    } catch (error) {
      if (!sameDialog() || scopeKey !== currentUiScopeKey()) return;
      const delayMs = snapshotExportRetryDelayMs(error);
      if (delayMs !== null) {
        state.export.downloadRetryAtMs = Date.now() + delayMs;
        setStatus("The inventory is still refreshing. Retry the download when ready.");
      } else {
        setStatus(`Snapshot export failed: ${error.message || error}`, "error");
      }
    } finally {
      if (state.export.downloadController === controller) {
        state.export.downloadController = null;
        state.export.running = false;
      }
      syncSnapshotExportDialog();
    }
  }

  function checkChange(error) {
    setStatus(error.message, "warning");
    void refreshSnapshot(false, "check-change");
  }

  async function refreshSnapshot(force = false, reason = force ? "manual-refresh" : "auto-refresh", completionIsCurrent = null) {
    const followsAction = reason === "check-change";
    const setStatus = readStatus(followsAction);
    const lightAtStart = state.lightUpdate;
    if (followsAction) reason = state.mappingReadback ? "mapping-readback" : "check-change";
    if (state.snapshotMode) {
      setStatus("Offline snapshot export. Live refresh is disabled.", "error");
      return;
    }
    const refreshToken = ++state.latestRefreshToken;
    if (!followsAction) state.lastPrimaryRefresh = refreshToken;
    state.refreshesInFlight += 1;
    cancelAutoRefreshTimer();
    const mappingDraftAtStart = Boolean(state.mappingFormDirty);
    // Background refreshes keep quiet: progress shows in the countdown strip
    // and an earlier error stays on the status line until the user acts.
    const background = reason === "auto-refresh" || String(reason).endsWith("-led-verify") || reason === "check-change";
    const perfRun = beginUiPerfRun(reason, {
      systemId: state.selectedSystemId,
      enclosureId: state.selectedEnclosureId,
    });
    try {
      if (!background) {
        setStatus(refreshStatusMessage(force, reason));
      }
      const params = buildSelectionParams();
      params.set("force", force ? "true" : "false");
      const readInventory = () => fetchJson(`/api/inventory?${params.toString()}`, {
        waitStatus: () => force && reason === "manual-refresh" && refreshToken === state.latestRefreshToken && statusText,
      });
      // A page load or scope switch answered "still refreshing" (no cached
      // view of this scope yet) is retried with the wait shown (#1144). A
      // forced Refresh already joins the running refresh and is never sent
      // twice; background refreshes stay quiet and try again on their timer.
      const snapshot = force || background
        ? await readInventory()
        : await retryBusyRead(readInventory, {
          isCurrent: () => refreshToken === state.latestRefreshToken && (!completionIsCurrent || completionIsCurrent()),
          // After a write the bays stay hidden, so that read waits for the server.
          limit: reason === "mapping-readback" ? Infinity : null,
          onRetry: (attempt, delayMs) => reason === "mapping-readback" || setStatus(`${refreshStatusMessage(force, reason)} ${busyReadRetryMessage(attempt, delayMs)}`),
        });
      if (refreshToken !== state.latestRefreshToken || (completionIsCurrent && !completionIsCurrent())) {
        if (perfRun && state.uiPerf.currentRun?.id === perfRun.id) {
          archiveUiPerfRun(perfRun, "superseded");
        }
        return;
      }
      if (!mappingDraftAtStart && state.mappingFormDirty) {
        if (perfRun && state.uiPerf.currentRun?.id === perfRun.id) {
          archiveUiPerfRun(perfRun, "mapping-draft");
        }
        if (!setStatus("Refresh result set aside because you started editing a bay while it ran.")) {
          state.inventoryCheckMissed = true; // Said above the grid instead.
          renderStorageViewRuntimeStatus();
        }
        // A system or enclosure switch left the storage views loading; finish
        // that reload so the selector does not stay on "(previous)".
        if (state.storageViewsRuntimeLoading) {
          void fetchStorageViewRuntime(force, true, followsAction, setStatus);
        }
        return;
      }
      if (perfRun && state.uiPerf.currentRun?.id === perfRun.id) {
        perfRun.inventoryResponseAt = uiPerfNow();
      }
      if (followsAction && lightAtStart !== state.lightUpdate) return refreshSnapshot(false, "check-change");
      const readback = state.mappingReadback;
      applySnapshot(snapshot);
      invalidateHistoryCaches();
      renderAll();
      void fetchStorageViewRuntime(force, true, followsAction, setStatus);
      if (state.sasFabric.open) {
        void fetchSasFabric(force, true, followsAction, setStatus);
      }
      await waitForNextPaint();
      if (refreshToken !== state.latestRefreshToken || (completionIsCurrent && !completionIsCurrent())) {
        if (perfRun && state.uiPerf.currentRun?.id === perfRun.id) {
          archiveUiPerfRun(perfRun, "superseded");
        }
        return;
      }
      if (perfRun && state.uiPerf.currentRun?.id === perfRun.id) {
        perfRun.renderPaintAt = uiPerfNow();
        perfRun.systemId = state.selectedSystemId;
        perfRun.enclosureId = state.selectedEnclosureId;
        perfRun.historyTracked = !state.snapshotMode && state.history.configured;
      }
      renderUiPerfPanel();
      void refreshHistoryStatus(true).finally(() => {
        if (refreshToken === state.latestRefreshToken) {
          completeUiPerfHistory(perfRun);
        }
      });
      setUiPerfSmartPending(
        perfRun,
        !state.snapshotMode && candidateSlotsForSmartPrefetch().length > 0,
        currentSmartPrefetchScopeKey()
      );
      scheduleSmartPrefetch();
      ensureHeatmapData();
      maybeFinalizeUiPerfRun(perfRun);
      if (!background) {
        setStatus(state.inventoryStale ? "" : "Up to date.");
      } else if (state.refreshErrorShown) setStatus(state.inventoryStale ? "" : "Up to date.");
      if (readback && (readback.light || readback.scope === currentUiScopeKey())) setStatus(readback.light || (state.inventoryStale ? "" : "Up to date."), readback.light ? "warning" : "info", Boolean(readback.light));
    } catch (error) {
      if (completionIsCurrent && !completionIsCurrent()) {
        if (perfRun && state.uiPerf.currentRun?.id === perfRun.id) {
          archiveUiPerfRun(perfRun, "superseded");
        }
        return;
      }
      if (perfRun && state.uiPerf.currentRun?.id === perfRun.id) {
        archiveUiPerfRun(perfRun, "error", error.message || String(error));
      }
      if (refreshToken === state.latestRefreshToken) {
        if (force && error.unknown) return checkChange(error);
        if (state.storageViewsRuntimeLoading) {
          state.storageViewsRuntimeError = "Inventory refresh failed; storage view freshness is unverified.";
        }
        state.storageViewsRuntimeLoading = false;
        renderStorageViewRuntimeStatus();
        markHistoryCachesStale(error);
        renderHistoryPanel();
        renderHeatmapControls();
        if (setStatus(`Refresh failed: ${error.message || error}`, "error")) state.refreshErrorShown = true;
        else {
          state.inventoryCheckMissed = true;
          renderStorageViewRuntimeStatus();
        }
        // The bays are still hidden after a write: go on waiting for the server.
        if (state.mappingReadback && state.mappingReadback.scope === currentUiScopeKey() && busyReadRetryDelayMs(error) !== null) void refreshSnapshot(false, followsAction ? "check-change" : "mapping-readback");
      }
    } finally {
      state.refreshesInFlight = Math.max(0, state.refreshesInFlight - 1);
      if (state.refreshesInFlight === 0) {
        scheduleAutoRefresh();
      }
    }
  }

  async function sendLedAction(action) {
    if (state.snapshotMode) {
      setStatus("Locate lights cannot be changed in an offline copy.", "error");
      return;
    }
    if (writeBlockedByPolicy()) {
      return;
    }
    const slot = getSelectedLiveSlot();
    if (!slot) {
      reportStorageViewActionMismatch();
      return;
    }
    const grantReason = ledBootstrapWriteReason(slot, action);
    if (grantReason) {
      setStatus(grantReason, "error");
      return;
    }
    if (!slot.led_supported) {
      setStatus(slot.led_reason || `LED control is unavailable for slot ${slot.slot_label}.`, "error");
      return;
    }
    const mutation = captureMutationContext("sendLedAction");
    if (!mutation) return;
    const originSnapshot = cloneJsonValue(state.snapshot);
    let notice = "";
    // Slot labels repeat across shelves. A result that lands after the
    // operator moved to another system or enclosure names where it came from.
    const reportLocate = (message, tone) => {
      const stillCurrent = mutation.scope === currentUiScopeKey() && inventoryScopeMatchesSelection();
      const text = notice ? `${message} ${notice}` : message;
      const buttonTop = detailLedControls.getBoundingClientRect().top;
      // A notice about this bay's disk always names the shelf: the line stays when a person opens another view.
      setStatus((stillCurrent && !notice) || !mutation.label ? text : `${mutation.label}: ${text}`, notice ? "warning" : tone);
      // A failed request says nothing new about the light, so an earlier warning stays.
      if (!isSelectedBay(mutation) || (tone === "error" && state.lightNotice?.tone === "warning")) return;
      showLightNotice(notice || tone ? { ...mutation, text: notice || message, tone: notice ? "warning" : tone } : null);
      if (!state.lightNotice || buttonTop < 0 || buttonTop > window.innerHeight) return;
      // The status line above can grow. Keep the tapped button still, and scroll only as far as the notice needs.
      window.scrollBy({ top: detailLedControls.getBoundingClientRect().top - buttonTop, behavior: "instant" });
      detailLightNotice.scrollIntoView({ block: "nearest", behavior: "instant" });
    };
    let retainedSnapshot = null;
    let succeeded = false;
    try {
      setStatus(`${action === "IDENTIFY" ? "Turning on" : "Turning off"} the locate light for slot ${slot.slot_label}...`);
      const payload = await sendScopedRequest(`/api/slots/${slot.slot}/led`, {
        waitStatus: () => isSelectedBay(mutation) && statusText,
        method: "POST",
        readUiAuth: true,
        body: JSON.stringify({ action, shown_serial: slot.serial || null }),
      });
      succeeded = true;
      notice = payload.warning || "";
      const patchResult = (snapshot) => {
        if (!snapshot || !Array.isArray(snapshot.slots) || typeof payload.identify_active !== "boolean") {
          return snapshot;
        }
        const matchingSlot = snapshot.slots.find((item) => Number(item.slot) === Number(payload.slot));
        if (matchingSlot) {
          // Authoritative inventory wins over a locally retained legacy state,
          // including after a refresh while locate is on. Never retain identify.
          const baseStates = ["healthy", "fault", "empty", "unknown", "unmapped"];
          const authoritative = baseStates.includes(matchingSlot.non_identify_state)
            ? matchingSlot.non_identify_state : null;
          if (baseStates.includes(matchingSlot.state)) {
            matchingSlot.state_before_identify = matchingSlot.state;
          }
          matchingSlot.identify_active = payload.identify_active;
          if (payload.identify_active) {
            matchingSlot.state = "identify";
          } else if (matchingSlot.state === "identify") {
            // Legacy pre-lit snapshots can lack both base states. Presence is
            // not enough to distinguish unknown/unmapped/healthy/empty bays.
            const raw = matchingSlot.raw_status || {};
            const health = [matchingSlot.health, raw.status, raw.value]
              .filter(Boolean).join(" ").toLowerCase().replaceAll("noncritical", "non-crit-code");
            // Match the server's allowlisted status fields, never arbitrary
            // descriptions or identifiers that happen to contain "fault".
            const status = [raw.status, raw.value, raw.value_raw, raw.state, raw.sas_device_type]
              .filter(value => value != null && typeof value !== "object").join(" ").toLowerCase();
            const faulty = raw.ses_fault_sensed || raw.ses_fault_requested
              || /fault|degrad|fail|unavail|offline|removed|critical/.test(health)
              || /(?:^|[^a-z0-9])fault/.test(status);
            const retained = baseStates.includes(matchingSlot.state_before_identify)
              ? matchingSlot.state_before_identify : null;
            matchingSlot.state = authoritative || retained
              || (raw.present === false ? "empty" : faulty ? "fault" : "unknown");
          }
        }
        return snapshot;
      };
      const currentSnapshotMatchesOrigin = mutation.scope === currentUiScopeKey()
        && inventoryScopeMatchesSelection();
      if (currentSnapshotMatchesOrigin) {
        state.lightUpdate = mutation;
        patchResult(state.snapshot);
        retainedSnapshot = cloneJsonValue(state.snapshot);
        renderAll();
      } else {
        // The operator may have loaded newer inventory for this shelf while
        // the reply was slow. Patch only the LED state into the newest copy
        // we hold; never put the older origin snapshot back over it.
        const cacheKey = snapshotReuseCacheKey(mutation.systemId, originSnapshot?.selected_enclosure_id || null);
        const cached = state.snapshotReuseCache?.[cacheKey];
        const newest = cached && snapshotUpdatedMs(cached) >= snapshotUpdatedMs(originSnapshot)
          ? cloneJsonValue(cached)
          : originSnapshot;
        retainedSnapshot = patchResult(newest);
      }

      const requestedState = payload.requested_active === false ? "off" : "on";
      if (payload.partial === true) {
        reportLocate(`Locate light ${requestedState} was read back through one enclosure path for slot ${slot.slot_label}, but another path failed. Not all paths are confirmed.`, "warning");
      } else if (payload.confirmed === true) {
        reportLocate(`Locate light ${requestedState} for slot ${slot.slot_label}, confirmed through ${locateLightSourceLabel(slot)}.`);
      } else if (payload.confirmed === false) {
        reportLocate(`The enclosure did not confirm the locate light is ${requestedState} for slot ${slot.slot_label}.`, "warning");
      } else {
        reportLocate(`The locate light request was sent for slot ${slot.slot_label}, but this system cannot confirm it immediately.`, "warning");
      }
    } catch (error) {
      if (error.unknown) {
        succeeded = null;
        reportLocate(`No answer from the server. Result unknown. The light for bay ${slot.slot_label} may have changed. Check the bay and refresh.`, "warning");
        if (mutation.scope === currentUiScopeKey()) void refreshSnapshot(false, "check-change");
        return;
      }
      handleWriteRejection(error);
      reportLocate(`Could not change the locate light for slot ${slot.slot_label}: ${error.message || error}`, "error");
    } finally {
      const retainedKey = retainedSnapshot
        ? snapshotReuseCacheKey(mutation.systemId, retainedSnapshot.selected_enclosure_id || null)
        : null;
      // finishMutationContext() clears this system's reuse cache, so read the
      // entries first and re-store only if the retained copy is not older.
      // The system selector reopens the automatic entry (system::__auto__),
      // so restore it too when it held this same shelf.
      const autoKey = retainedSnapshot ? snapshotReuseCacheKey(mutation.systemId, null) : null;
      const cachedBeforeFinish = retainedKey ? state.snapshotReuseCache?.[retainedKey] : null;
      const autoBeforeFinish = autoKey && autoKey !== retainedKey ? state.snapshotReuseCache?.[autoKey] : null;
      finishMutationContext(mutation, succeeded);
      if (retainedSnapshot) {
        state.snapshotReuseCache ||= {};
        const retainedStored = !(cachedBeforeFinish
          && snapshotUpdatedMs(cachedBeforeFinish) > snapshotUpdatedMs(retainedSnapshot));
        if (retainedStored) state.snapshotReuseCache[retainedKey] = retainedSnapshot;
        const originScope = retainedSnapshot.selected_enclosure_id || null;
        const autoScope = autoBeforeFinish ? autoBeforeFinish.selected_enclosure_id || null : null;
        const scopeParts = (scope) => new Set(String(scope || "").split("+").filter(Boolean));
        const autoParts = scopeParts(autoScope);
        if (autoBeforeFinish && autoScope === originScope) {
          if (retainedStored && snapshotUpdatedMs(autoBeforeFinish) <= snapshotUpdatedMs(retainedSnapshot)) {
            state.snapshotReuseCache[autoKey] = cloneJsonValue(retainedSnapshot);
          }
        } else if (autoBeforeFinish && ![...scopeParts(originScope)].some((part) => autoParts.has(part))) {
          // The automatic entry now points at another shelf of this system,
          // which this locate did not change: keep it so the system selector
          // can still reopen it. A combined view that includes this shelf may
          // show the old light state, so it is dropped and refreshed instead.
          state.snapshotReuseCache[autoKey] = autoBeforeFinish;
        }
      }
    }
  }

  // TrueNAS disk inventory sync: per-system action group in the enclosure
  // header. A confirm dialog guards it; it runs behind the same write gate as
  // the LED route.
  function diskInventorySyncPlatformSupported(platform) {
    return platform === "core" || platform === "scale";
  }

  function diskInventorySyncModeSpec(mode) {
    switch (mode) {
      case "multipath":
        return {
          label: "Sync multipath table",
          progressLabel: "multipath table",
          explanation: "Asks TrueNAS to rebuild its multipath table. Pools and data are not touched.",
        };
      case "full":
        return {
          label: "Full disk sync",
          progressLabel: "disk inventory",
          explanation: "Asks TrueNAS to re-scan all of its disks. Pools and data are not touched.",
        };
      default:
        return null;
    }
  }

  function ledBootstrapWriteReason(slot, action) {
    return action !== "CLEAR" && ["ssh", "scale_sg_ses", "quantastor_sg_ses"].includes(slot.led_backend)
      ? bootstrapWriteReason() : "";
  }

  function bootstrapWriteReason() {
    const snapshot = state.snapshot;
    const grant = snapshot?.selected_system_id && snapshot.selected_system_id === state.selectedSystemId
      ? snapshot.capabilities?.write_rules_installed : null;
    if (grant?.status === "available") return "";
    return grant?.summary || 'Write permissions are unverified. In Admin, rerun service-account bootstrap with "Allow identify lights and TrueNAS disk inventory sync" selected.';
  }

  function diskInventorySyncModeAvailability(mode) {
    const platform = currentPlatform();
    if (!diskInventorySyncPlatformSupported(platform)) {
      return {
        available: false,
        reason: "Only available on TrueNAS.",
      };
    }
    if (typeof writePolicyAllowsWrites === "function" && !writePolicyAllowsWrites()) {
      const reason = typeof writePolicyReason === "function"
        ? writePolicyReason()
        : "Changes are turned off on this server.";
      return { available: false, reason };
    }
    if (mode === "multipath" && platform !== "core") {
      return { available: false, reason: "Multipath table sync is only available on TrueNAS CORE." };
    }
    const ssh = state.snapshot?.sources?.ssh;
    if (!ssh || ssh.enabled === false) {
      return {
        available: false,
        reason: "SSH is off for this system, so the app cannot ask TrueNAS to re-scan its disks.",
      };
    }
    const grantReason = bootstrapWriteReason();
    if (grantReason) return { available: false, reason: grantReason };
    if (state.diskInventorySync[mode] || (state.diskInventorySync.inFlight && !state.diskInventorySync.mode)) {
      return { available: false, reason: "A disk re-scan request is already running for this system." };
    }
    return { available: true, reason: "" };
  }

  function renderDiskInventorySyncControls() {
    if (!diskInventorySyncControls) {
      return;
    }
    const platform = currentPlatform();
    const showGroup = !state.snapshotMode && diskInventorySyncPlatformSupported(platform);
    const notice = document.getElementById("bootstrap-write-notice");
    if (notice) {
      const sudoControls = (showGroup && state.snapshot?.sources?.ssh?.enabled)
        || state.snapshot?.slots?.some(slot => slot.led_supported && ledBootstrapWriteReason(slot, "IDENTIFY"));
      const reason = !state.snapshotMode && sudoControls ? bootstrapWriteReason() : "";
      notice.textContent = reason;
      notice.classList.toggle("hidden", !reason);
    }
    diskInventorySyncControls.classList.toggle("hidden", !showGroup);
    if (!showGroup) {
      return;
    }
    diskInventorySyncButtons.forEach((button) => {
      const mode = button.dataset.diskInventorySyncMode;
      const spec = diskInventorySyncModeSpec(mode);
      if (!spec) {
        return;
      }
      button.classList.toggle("hidden", mode === "multipath" && platform !== "core");
      const availability = diskInventorySyncModeAvailability(mode);
      button.disabled = !availability.available;
      button.title = availability.available ? spec.explanation : availability.reason;
      button.textContent = spec.label;
    });
  }

  function diskInventorySyncConfirmText(mode) {
    return mode === "multipath"
      ? "Ask TrueNAS to rebuild its multipath table? Pools and data are not touched. This takes about a minute."
      : "Ask TrueNAS to re-scan its disks? Pools and data are not touched. This takes about a minute.";
  }

  async function handleDiskInventorySyncClick(mode) {
    if (state.snapshotMode) {
      setStatus("TrueNAS disk inventory sync is disabled in an offline snapshot export.", "error");
      return;
    }
    const availability = diskInventorySyncModeAvailability(mode);
    if (!availability.available) {
      renderDiskInventorySyncControls();
      setStatus(availability.reason, "error");
      return;
    }
    const systemId = state.selectedSystemId || state.snapshot?.selected_system_id || null;
    if (!(await confirmActionDialog(`${diskInventorySyncModeSpec(mode).label}?`, diskInventorySyncConfirmText(mode), "Run sync"))) {
      return;
    }
    void runDiskInventorySync(mode, systemId);
  }

  function formatDiskInventorySyncResult(result) {
    const parts = [];
    if (result?.state) {
      parts.push(`state ${result.state}`);
    }
    if (Number.isInteger(result?.job_id)) {
      parts.push(`job ${result.job_id}`);
    }
    if (Number.isFinite(result?.elapsed_seconds)) {
      parts.push(`${Math.round(result.elapsed_seconds)} s`);
    }
    const summary = parts.length ? ` (${parts.join(", ")})` : "";
    const error = typeof result?.error === "string" && result.error ? ` ${result.error}` : "";
    return `${result?.message || "Disk re-scan finished."}${summary}${error}`;
  }

  function renderDiskInventorySyncStatuses() {
    const systemId = state.selectedSystemId || state.snapshot?.selected_system_id;
    const rows = (state.diskInventorySync.statuses || []).filter((row) => row.systemId === systemId && row.result);
    if (!rows.length) return;
    const failed = (row) => ["FAILED", "ABORTED"].includes(row.result.state);
    rows.sort((a, b) => Number(failed(b)) - Number(failed(a)));
    setStatus(rows.map((row) => `${diskInventorySyncModeSpec(row.mode).label}: ${formatDiskInventorySyncResult(row.result)}`).join(" | "),
      rows.some(failed) ? "error" : "info");
  }

  async function runDiskInventorySync(
    mode,
    systemId = state.selectedSystemId || state.snapshot?.selected_system_id,
  ) {
    const spec = diskInventorySyncModeSpec(mode);
    if (!spec || !systemId) {
      setStatus("Select a system before syncing its TrueNAS disk inventory.", "error");
      return;
    }
    if (typeof writeBlockedByPolicy === "function" && writeBlockedByPolicy()) {
      return;
    }
    if (state.diskInventorySync[mode]) return;
    const sequence = state.diskInventorySync.sequence = (state.diskInventorySync.sequence || 0) + 1;
    const owner = { mode, systemId, sequence, result: null };
    let statusOwner = owner;
    let observationKey = null;
    const observations = state.diskInventorySync.observations ||= new Map();
    const publish = (result) => {
      if (statusOwner.superseded) return;
      statusOwner.result = result;
      const rows = state.diskInventorySync.statuses ||= [];
      const terminal = (value) => ["SUCCESS", "FAILED", "ABORTED"].includes(value?.state);
      if (terminal(result)) {
        const peers = rows.filter((row) => row !== statusOwner && row.systemId === systemId && row.mode === mode);
        // Outcomes are ordered by this page's admission sequence. TrueNAS job IDs
        // restart with its middleware, so they only match a watcher to its job.
        const compare = (row) => statusOwner.sequence - row.sequence;
        if (peers.some((row) => terminal(row.result) && compare(row) < 0)) {
          statusOwner.superseded = true;
        } else {
          peers.filter((row) => compare(row) > 0).forEach((row) => { row.superseded = true; });
        }
        for (let index = rows.length - 1; index >= 0; index -= 1) {
          if (rows[index].superseded) rows.splice(index, 1);
        }
      }
      if (!statusOwner.superseded && !rows.includes(statusOwner)) rows.push(statusOwner);
      if (systemId === (state.selectedSystemId || state.snapshot?.selected_system_id)) renderDiskInventorySyncStatuses();
    };
    const releaseAdmission = () => {
      if (state.diskInventorySync[mode] === owner) delete state.diskInventorySync[mode];
      state.diskInventorySync.inFlight = Boolean(state.diskInventorySync.full || state.diskInventorySync.multipath);
      renderDiskInventorySyncControls();
    };
    state.diskInventorySync[mode] = owner;
    state.diskInventorySync.inFlight = true;
    state.diskInventorySync.mode = mode;
    renderDiskInventorySyncControls();
    const startedAt = Date.now();
    const showProgress = () => {
      const elapsed = Math.round((Date.now() - startedAt) / 1000);
      publish({ message: `Syncing TrueNAS ${spec.progressLabel}... ${elapsed} s` });
    };
    showProgress();
    const progressTimerId = window.setInterval(showProgress, 1000);
    let pollTimerId = null;
    const activeAuthToken = state.writeAuthRequestToken || 0;
    try {
      let result;
      try {
        result = await fetchJson(`/api/systems/${encodeURIComponent(systemId)}/disk-inventory-sync`, {
          method: "POST",
          readUiAuth: true,
          body: JSON.stringify({ mode, confirm: true }),
        });
      } catch (error) {
        if (error.status !== 409) throw error;
        result = typeof error.detail === "object" && error.detail !== null
          ? error.detail : { state: "UNKNOWN", message: error.detail || error.message };
      } finally {
        // Only POST owns admission. Observing an earlier job never fences a new
        // confirmed request; the backend decides whether that request is busy.
        releaseAdmission();
      }
      window.clearInterval(progressTimerId);
      if (mode === "full" && Number.isInteger(result?.job_id)) {
        observationKey = `${systemId}/${result.job_id}`;
        if (observations.has(observationKey)) {
          state.diskInventorySync.statuses = state.diskInventorySync.statuses.filter((row) => row !== owner);
          statusOwner = observations.get(observationKey);
          publish(result);
          return;
        }
        observations.set(observationKey, owner);
      }
      // Observe only. Never replay the POST when a job is queued or running.
      for (let attempt = 0; attempt < 720; attempt += 1) {
        if (systemId !== (state.selectedSystemId || state.snapshot?.selected_system_id)) break;
        publish(result);
        if (!["WAITING", "RUNNING", "UNKNOWN"].includes(result?.state) || !Number.isInteger(result?.job_id)) break;
        await new Promise((resolve) => {
          pollTimerId = window.setTimeout(resolve, 5000);
        });
        pollTimerId = null;
        if (systemId !== (state.selectedSystemId || state.snapshot?.selected_system_id)) break;
        const pollAuthToken = state.writeAuthRequestToken || 0;
        try {
          result = await fetchJson(`/api/systems/${encodeURIComponent(systemId)}/disk-inventory-sync?job_id=${result.job_id}`, {
            method: "GET", readUiAuth: true,
          });
        } catch (error) {
          const status = Number(error?.status);
          if (status === 401 || status === 403) {
            if (pollAuthToken === (state.writeAuthRequestToken || 0) && typeof handleWriteRejection === "function") {
              handleWriteRejection(error);
            }
            result = {
              state: "UNKNOWN",
              job_id: result?.job_id,
              message: `Could not check the disk sync job: ${error?.message || error}`,
            };
            break;
          }
          result = { state: "UNKNOWN", job_id: result?.job_id,
            message: "The disk sync job's state is unknown. Checking again; TrueNAS will queue a new sync if requested." };
        }
      }
      if (statusOwner.result !== result) publish(result);
      if (!statusOwner.superseded && result?.state === "SUCCESS" && systemId === (state.selectedSystemId || state.snapshot?.selected_system_id)) {
        try {
          await refreshSnapshot(true, "manual-refresh", () => !statusOwner.superseded
            && systemId === (state.selectedSystemId || state.snapshot?.selected_system_id));
          publish(result);
        } catch (_error) {
          publish({ ...result, message: `${result.message} The inventory refresh is unavailable; refresh again.` });
        }
      }
    } catch (error) {
      window.clearInterval(progressTimerId);
      if (activeAuthToken === (state.writeAuthRequestToken || 0) && typeof handleWriteRejection === "function") {
        handleWriteRejection(error);
      }
      if (error.unknown) {
        publish({ state: "UNKNOWN", message: error.message });
        if (systemId !== state.selectedSystemId || activeAuthToken !== (state.writeAuthRequestToken || 0)) return;
        if (mode !== "full") return void refreshSnapshot(false, "check-change");
        // An observed job may predate our POST. Do not adopt it or start another poll loop.
        const job = await fetchJson(`/api/systems/${encodeURIComponent(systemId)}/disk-inventory-sync`, { readUiAuth: true }).catch(() => null);
        if (Number.isInteger(job?.job_id)) publish({ state: "UNKNOWN", message: `${error.message} Tracked job ${job.job_id}: ${job.state}.` });
      } else publish({ state: "FAILED", message: `TrueNAS disk inventory sync failed: ${error.message || error}` });
    } finally {
      window.clearInterval(progressTimerId);
      if (pollTimerId !== null && typeof window.clearTimeout === "function") {
        window.clearTimeout(pollTimerId);
        pollTimerId = null;
      }
      releaseAdmission();
      if (observations.get(observationKey) === owner) observations.delete(observationKey);
      // Limit finished history, not outstanding requests or watched jobs. A
      // late completion gets a fresh place in history, but cannot revive a superseded job.
      const rows = state.diskInventorySync.statuses;
      const index = rows.indexOf(owner);
      if (index !== -1) {
        owner.finished = true;
        rows.splice(index, 1);
        rows.push(owner);
        const finished = rows.filter(row => row.finished);
        if (finished.length > 8) {
          const oldest = finished[0];
          rows.splice(rows.indexOf(oldest), 1);
          if (oldest.systemId === (state.selectedSystemId || state.snapshot?.selected_system_id)) renderDiskInventorySyncStatuses();
        }
      }
    }
  }

  // The server refused a bay-assignment save or clear because another disk
  // now sits in the bay (#1141). The draft belongs to the old disk: drop it,
  // reload the view so the bay shows the new disk, and say why.
  async function reloadAfterMappingDiskChange(error) {
    const message = error.detail || error.message;
    state.mappingFormScopeKey = null;
    state.mappingFormValuesKey = null;
    state.mappingFormBaseRevision = null;
    state.mappingFormDirty = false;
    await refreshSnapshot(false, "mapping-disk-changed");
    setStatus(message, "error");
  }

  function applyMappingChangeSnapshot(mutation, result) {
    const current = mutationContextIsCurrent(mutation);
    const elsewhere = !current && mutation.scope !== currentUiScopeKey();
    // A failed readback puts its warning in the snapshot too. A light warning is only in the write result.
    const beforeChange = result.snapshot?.warnings?.find((text) => text && result.warning?.endsWith(text));
    const stale = Boolean(beforeChange);
    const lightText = (stale ? result.warning.slice(0, -beforeChange.length) : result.warning || "").trim();
    // Bay numbers repeat across shelves, and the warning stays when a person opens another one.
    const light = lightText && mutation.label ? `${mutation.label}: ${lightText}` : lightText;
    // Until the other shelf loads, the page still holds the written one's old bays.
    if (elsewhere && mutation.scope !== JSON.stringify([state.snapshot?.selected_system_id || null, state.snapshot?.selected_enclosure_id || null])) {
      // Saved views belong to the system, so a write on another shelf outdates them too.
      if (mutation.systemId === state.selectedSystemId && !state.mappingReadback) {
        state.storageViewsOutdated = true;
        if (state.selectedStorageViewRuntimeId && selectedSasFabricTrace()?.kind === "bay") syncSasFabricTraceToSlot(sasFabricBayForViewSlot(state.selectedSlot));
        renderAll();
        void fetchStorageViewRuntime(false, true);
      }
      if (light) setStatus(light, "warning");
      return false;
    }

    // Also retire reads started *during* the write. A newer draft, selection
    // or refresh owns the UI, not this reply. Read its shelf again instead.
    const checked = mutation.epoch >= (state.lastPrimaryRefresh || 0) && mutation.epoch < state.latestRefreshToken;
    if (!elsewhere) state.latestRefreshToken += 1;
    // This save turned the light off, so the notice goes. Not if the light was tapped again since, or still reads as on.
    if (mutation.clearsNotice && mutation.clearsNotice === state.lightNotice && !light
      && (stale || !result.snapshot?.slots?.some((item) => item.slot === result.mapping?.slot && item.identify_active))) showLightNotice(null);
    if (!current || stale) {
      state.mappingReadback = {
        scope: mutation.scope,
        warning: stale ? result.warning : "Bay assignments changed. The bays are hidden until they are read again.",
        light,
      };
      state.storageViewsOutdated = true;
      state.storageViewsRuntimeRequestToken += 1;
      state.storageViewsRuntimeLoading = false;
      state.storageViewsRuntimeError = null;
      resetSasFabricData(true);
      invalidateSmartRequests();
      state.smartSummaries = {};
      invalidateHistoryCaches();
      renderScopeAvailability();
      // A refresh that ran in between does not turn the saved form into a new draft.
      if (mutationContextIsCurrent({ ...mutation, epoch: state.latestRefreshToken })) {
        state.mappingFormDirty = false;
        state.mappingFormScopeKey = null;
      }
      if (!elsewhere) void refreshSnapshot(false, checked ? "check-change" : "mapping-readback");
      return false;
    }
    applySnapshot(result.snapshot, true);
    invalidateHistoryCaches();
    state.mappingFormScopeKey = null;
    renderAll();
    void fetchStorageViewRuntime(false, true);
    if (state.sasFabric?.open) void fetchSasFabric(false, true);
    scheduleSmartPrefetch();
    return true;
  }

  async function saveMapping(event) {
    if (state.snapshotMode) {
      setStatus("Mapping changes are disabled in an offline snapshot export.", "error");
      return;
    }
    event.preventDefault();
    if (writeBlockedByPolicy()) {
      return;
    }
    const slot = getSelectedLiveSlot();
    if (!slot) {
      reportStorageViewActionMismatch();
      return;
    }
    if (slot.mapping_supported === false) {
      setStatus(
        slot.mapping_reason
          || "This disk has no fixed bay, so it cannot be assigned.",
        "error",
      );
      return;
    }
    if (state.mappingFormScopeKey !== mappingFormScopeKey(slot) || !state.mappingFormBaseRevision) {
      setStatus("Mapping revision is unavailable. Refresh inventory before saving.", "error");
      return;
    }
    const formData = new FormData(mappingForm);
    const payload = {
      expected_revision: state.mappingFormBaseRevision,
      serial: formData.get("serial") || null,
      device_name: formData.get("device_name") || null,
      gptid: formData.get("gptid") || null,
      notes: formData.get("notes") || null,
      clear_identify_after_save: Boolean(formData.get("clear_identify_after_save")),
    };

    const mutation = captureMutationContext("saveMapping");
    if (!mutation) return;
    if (payload.clear_identify_after_save) mutation.clearsNotice = state.lightNotice;
    let succeeded = false;
    try {
      setStatus(`Saving bay assignment for bay ${slot.slot_label}...`);
      const result = await sendScopedRequest(`/api/slots/${slot.slot}/mapping`, {
        waitStatus: () => mutationContextIsCurrent(mutation) && statusText,
        method: "POST",
        readUiAuth: true,
        body: JSON.stringify(payload),
      });
      succeeded = true;
      if (!applyMappingChangeSnapshot(mutation, result)) return;
      const warning = result.warning && [mutation.label, result.warning].filter(Boolean).join(": ");
      setStatus(warning || `Saved mapping for slot ${slot.slot_label}.`, warning ? "warning" : "info");
    } catch (error) {
      if (error.unknown) succeeded = null;
      // A check invalidates the save's snapshot, not the refusal of that save.
      if (mutation.epoch >= (state.lastPrimaryRefresh || 0)) mutation.epoch = state.latestRefreshToken;
      if (!mutationContextIsCurrent(mutation)) return;
      if (Number(error?.status) === 409 && error?.code === "mapping_disk_changed") {
        await reloadAfterMappingDiskChange(error);
        return;
      }
      if (error.unknown) return checkChange(error);
      handleWriteRejection(error);
      setStatus(`Save mapping failed: ${error.message || error}`, "error");
    } finally {
      finishMutationContext(mutation, succeeded);
    }
  }

  async function clearMapping() {
    if (state.snapshotMode) {
      setStatus("Mapping changes are disabled in an offline snapshot export.", "error");
      return;
    }
    if (writeBlockedByPolicy()) {
      return;
    }
    const slot = getSelectedLiveSlot();
    if (!slot) {
      reportStorageViewActionMismatch();
      return;
    }
    if (slot.mapping_supported === false) {
      setStatus(
        slot.mapping_reason
          || "Manual mapping is unavailable because this disk has no stable physical location.",
        "error",
      );
      return;
    }
    if (!slot.mapping_clear_revision) {
      setStatus("Mapping revision is unavailable. Refresh inventory before clearing.", "error");
      return;
    }
    if (!(await confirmActionDialog(`Remove assignment for bay ${slot.slot_label}?`, `Clear the saved mapping for slot ${slot.slot_label}?`, "Remove assignment", clearMappingButton))) {
      return;
    }

    const mutation = captureMutationContext("clearMapping");
    if (!mutation) return;
    let succeeded = false;
    try {
      setStatus(`Clearing mapping for slot ${slot.slot_label}...`);
      const queryParams = new URLSearchParams();
      queryParams.set("expected_revision", slot.mapping_clear_revision);
      const result = await sendScopedRequest(
        `/api/slots/${slot.slot}/mapping`,
        { method: "DELETE", readUiAuth: true, waitStatus: () => mutationContextIsCurrent(mutation) && statusText },
        queryParams,
      );
      succeeded = true;
      if (!applyMappingChangeSnapshot(mutation, result)) return;
      setStatus(result.cleared === false
        ? `Bay ${slot.slot_label} had no saved assignment.`
        : `Cleared mapping for slot ${slot.slot_label}.`);
    } catch (error) {
      if (error.unknown) succeeded = null;
      // As in saveMapping, a check does not hide the refusal.
      if (mutation.epoch >= (state.lastPrimaryRefresh || 0)) mutation.epoch = state.latestRefreshToken;
      if (!mutationContextIsCurrent(mutation)) return;
      if (Number(error?.status) === 409 && error?.code === "mapping_disk_changed") {
        await reloadAfterMappingDiskChange(error);
        return;
      }
      if (error.unknown) return checkChange(error);
      handleWriteRejection(error);
      setStatus(`Clear mapping failed: ${error.message || error}`, "error");
    } finally {
      finishMutationContext(mutation, succeeded);
    }
  }

  async function exportMappings() {
    if (state.snapshotMode) {
      setStatus("Bay assignments cannot be backed up from an offline copy.", "error");
      return;
    }
    try {
      setStatus("Preparing the bay assignment backup...");
      const bundle = await sendScopedRequest("/api/mappings/export");
      const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json" });
      const objectUrl = window.URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = objectUrl;
      anchor.download = `slot-mappings-${formatScopeLabel()}.json`;
      document.body.appendChild(anchor);
      anchor.click();
      anchor.remove();
      window.URL.revokeObjectURL(objectUrl);
      const saved = bundle.mappings?.length || 0;
      setStatus(`Backed up ${saved} bay assignment${saved === 1 ? "" : "s"}.`);
    } catch (error) {
      setStatus(`Backup failed: ${error.message || error}`, "error");
    }
  }

  function mappingImportPreviewMessage(preview) {
    const formatValue = (value) => (
      value === null || value === undefined ? "∅" : String(value).replace(/\s+/g, " ")
    );
    const fieldLabels = {
      serial: "Serial",
      device_name: "Device",
      gptid: "Persistent ID",
      notes: "Notes",
    };
    const fieldLabel = (field) => fieldLabels[field] || String(field).replaceAll("_", " ");
    const formatRecord = (record) => Object.entries(record || {})
      .map(([field, value]) => `${fieldLabel(field)} ${formatValue(value)}`)
      .join(", ");
    const formatChanges = (changes) => Object.entries(changes || {})
      .map(([field, values]) => `${fieldLabel(field)}: ${formatValue(values.from)} → ${formatValue(values.to)}`)
      .join(", ");
    const formatEntries = (entries, detail) => {
      if (!Array.isArray(entries) || entries.length === 0) return "none";
      return entries
        .map((entry) => {
          // The file counts bays from 0. The question names the number on the bay (#2061).
          const identity = `${entry.enclosure_id || "default enclosure"} slot ${Number(formatSlotLabel(entry.slot))}`;
          const renderedDetail = detail(entry);
          return renderedDetail ? `${identity} [${renderedDetail}]` : identity;
        })
        .join(", ");
    };
    const additions = preview?.additions || [];
    const updates = preview?.updates || [];
    const removals = preview?.removals || [];
    const unchanged = preview?.unchanged || [];
    // Bays whose disk is not the one the backup names (#1141).
    const diskWarnings = preview?.disk_warnings || [];
    // A bay nobody read cannot be compared: its disk is listed apart and the
    // message never calls it empty (#1218).
    const changedDisks = diskWarnings.filter((entry) => entry.occupancy !== "unknown");
    const uncheckedDisks = diskWarnings.filter((entry) => entry.occupancy === "unknown");
    const formatDiskWarning = (entry) => {
      const label = fieldLabel(entry.field);
      const now = entry.current === null || entry.current === undefined
        ? "bay now empty"
        : `bay now ${label} ${formatValue(entry.current)}`;
      return `backup ${label} ${formatValue(entry.backup)}, ${now}`;
    };
    return [
      "Restore these bay assignments?",
      `Add (${additions.length}): ${formatEntries(additions, (entry) => formatRecord(entry.incoming))}`,
      `Update (${updates.length}): ${formatEntries(updates, (entry) => formatChanges(entry.changes))}`,
      `Remove (${removals.length}): ${formatEntries(removals, (entry) => formatRecord(entry.current))}`,
      `Unchanged (${unchanged.length}): ${formatEntries(unchanged, () => "")}`,
      ...(changedDisks.length ? [
        `This bay now holds a different disk (${changedDisks.length}): ${formatEntries(changedDisks, formatDiskWarning)}`,
      ] : []),
      ...(uncheckedDisks.length ? [
        `The current disk cannot be checked (${uncheckedDisks.length}): ${formatEntries(
          uncheckedDisks, (entry) => `backup ${fieldLabel(entry.field)} ${formatValue(entry.backup)}`,
        )}`,
      ] : []),
      ...(diskWarnings.length ? ["Confirming restores the backup's assignments to these bays anyway."] : []),
      "If the inventory changes before you confirm, the restore is canceled.",
    ].join("\n");
  }

  async function importMappingsFromFile(file) {
    if (state.snapshotMode) {
      setStatus("Bay assignments cannot be restored in an offline copy.", "error");
      return;
    }
    if (!file) return;
    if (writeBlockedByPolicy()) {
      if (mappingImportFile) {
        mappingImportFile.value = "";
      }
      return;
    }
    const unavailableReason = mappingImportUnavailableReason();
    if (unavailableReason) {
      setStatus(unavailableReason, "error");
      if (mappingImportFile) {
        mappingImportFile.value = "";
      }
      return;
    }
    const mutation = captureMutationContext("importMappingsFromFile");
    if (!mutation) return;
    state.mappingImportFileOwner = mutation;
    const selectedFile = mappingImportFile?.files?.[0];
    let succeeded = false;
    try {
      setStatus(`Previewing mappings from ${file.name}...`);
      const rawText = await file.text();
      if (!mutationContextIsCurrent(mutation)) return;
      const bundle = JSON.parse(rawText);
      const preview = await sendScopedRequest("/api/mappings/import/preview", {
        method: "POST",
        body: JSON.stringify(bundle),
      });
      if (!mutationContextIsCurrent(mutation)) return;
      if (!(await confirmActionDialog("Import bay assignments?", mappingImportPreviewMessage(preview), "Import assignments", importMappingsButton))) {
        setStatus("Mapping import canceled after preview.");
        return;
      }
      if (!mutationContextIsCurrent(mutation)) return;
      setStatus(`Importing confirmed mappings from ${file.name}...`);
      const result = await sendScopedRequest("/api/mappings/import", {
        method: "POST",
        readUiAuth: true,
        body: JSON.stringify({
          bundle,
          expected_revision: preview.revision,
          import_digest: preview.import_digest,
          confirmed: true,
        }),
      });
      succeeded = true;
      if (!applyMappingChangeSnapshot(mutation, result)) return;
      setStatus(`Restored ${result.imported} bay assignment${result.imported === 1 ? "" : "s"}.`);
    } catch (error) {
      if (error.unknown) succeeded = null;
      // As in saveMapping, a check does not hide the refusal.
      if (mutation.epoch >= (state.lastPrimaryRefresh || 0)) mutation.epoch = state.latestRefreshToken;
      if (!mutationContextIsCurrent(mutation)) return;
      if (Number(error?.status) === 409 && error?.code === "mapping_import_bays_changed") {
        // A bay the restore writes holds another disk than at its preview
        // (#1141): show the current bays, then ask for a new preview.
        await refreshSnapshot(false, "mapping-import-bays-changed");
        setStatus(error.detail || error.message, "error");
        return;
      }
      if (error.unknown) return checkChange(error);
      handleWriteRejection(error);
      setStatus(`Restore failed: ${error.message || error}`, "error");
    } finally {
      finishMutationContext(mutation, succeeded);
      // File cleanup belongs to this operation, even after its UI scope expires.
      // Compare File identity, not its name, and never retire a newer operation.
      if (state.mappingImportFileOwner === mutation) {
        if (mappingImportFile && mappingImportFile.files?.[0] === selectedFile) {
          mappingImportFile.value = "";
        }
        state.mappingImportFileOwner = null;
      }
    }
  }

  function prefillMapping() {
    const slot = getSelectedLiveSlot();
    if (!slot) return;
    if (slot.mapping_supported === false) {
      setStatus(
        slot.mapping_reason
          || "Manual mapping is unavailable because this disk has no stable physical location.",
        "error",
      );
      return;
    }
    mappingForm.serial.value = slot.serial || "";
    mappingForm.device_name.value = slot.device_name || "";
    mappingForm.gptid.value = slot.gptid || "";
    markMappingFormDirty();
  }

  function resetMappingForm() {
    const wasDirty = state.mappingFormDirty;
    mappingForm.serial.value = "";
    mappingForm.device_name.value = "";
    mappingForm.gptid.value = "";
    mappingForm.notes.value = "";
    state.mappingFormScopeKey = null;
    state.mappingFormValuesKey = null;
    state.mappingFormBaseRevision = null;
    state.mappingFormDirty = false;
    if (wasDirty && state.refreshesInFlight === 0) {
      scheduleAutoRefresh();
    }
  }

  function setMappingFormEnabled(enabled) {
    mappingForm.querySelectorAll("input, textarea, button").forEach((element) => {
      element.disabled = !enabled;
    });
    prefillMappingButton.disabled = !enabled;
    syncWritePolicyControls();
  }

  async function ensureSmartSummary(slot) {
    if (state.snapshotMode) {
      return;
    }
    const cacheKey = getSmartCacheKey(slot);
    if (!cacheKey) return;
    if (!smartEntryNeedsRead(state.smartSummaries[cacheKey])) {
      refreshHoveredTooltip();
      return;
    }

    const owner = startSmartRead(cacheKey);
    refreshHoveredTooltip();
    let payload = null;
    try {
      payload = await retryBusyRead(() => sendScopedRequest(`/api/slots/${slot.slot}/smart`, { signal: smartSummaryRequestSignal() }), {
        limit: owner.wasBusy ? 0 : undefined,
        isCurrent: () => state.smartSummaries[cacheKey] === owner,
        onRetry: (attempt, delayMs) => {
          owner.retryNote = busyReadRetryMessage(attempt, delayMs);
          if (getSelectedLiveSlot()?.slot === slot.slot) renderDetail();
          refreshHoveredTooltip();
        },
      });
      if (!settleSmartRead(cacheKey, owner, payload)) return;
    } catch (error) {
      if (!settleSmartRead(cacheKey, owner, null, error)) return;
    }

    // A saved chassis can number its bays differently.
    const paint = () => {
      if (getSelectedLiveSlot()?.slot === slot.slot) renderDetail();
      refreshHoveredTooltip();
      if (state.heatmap.enabled) refreshHeatmapTileOverlays();
    };
    paint();
    const entry = state.smartSummaries[cacheKey];
    payload?.pickup?.then((next) => {
      if (next === undefined && state.smartSummaries[cacheKey] === entry) {
        entry.requestedAt = 0;
        // Bays hovered later pushed it out. The selected one is asked for again now.
        const selected = getSelectedLiveSlot();
        if (!globalThis.document?.hidden && selected && getSmartCacheKey(selected) === cacheKey) void ensureSmartSummary(selected);
      } else if (next && settleSmartRead(cacheKey, entry, { ...next, polledAt: entry.requestedAt })) paint();
    });
  }

  async function ensureStorageViewSmartSummary(view, slot, smartPickup = null) {
    if (state.snapshotMode || !view || !slot || state.storageViewsOutdated) return;
    const cacheKey = getStorageViewSmartCacheKey(view, slot);
    if (!cacheKey || !smartEntryNeedsRead(state.smartSummaries[cacheKey])) return;

    const owner = startSmartRead(cacheKey);
    if (state.selectedStorageViewRuntimeId === view.id && state.hoveredSlot === slot.slot_index) {
      refreshHoveredTooltip();
    }
    let requestScope = null, payload = null;
    try {
      const params = buildSelectionParams();
      requestScope = params.toString();
      const scopedUrl = params.toString()
        ? `/api/storage-views/${encodeURIComponent(view.id)}/slots/${slot.slot_index}/smart?${params.toString()}`
        : `/api/storage-views/${encodeURIComponent(view.id)}/slots/${slot.slot_index}/smart`;
      // A storage-view slot cannot be matched to a disk until the inventory
      // view exists, so with none cached the read answers the retryable 503
      // "still refreshing". Retry it like the page's other reads, showing
      // the wait, while this request still owns the slot (#1144).
      payload = await retryBusyRead(() => fetchJson(scopedUrl, { signal: smartSummaryRequestSignal(), smartPickup }), {
        limit: owner.wasBusy ? 0 : undefined,
        isCurrent: () => state.smartSummaries[cacheKey] === owner && state.selectedStorageViewRuntimeId === view.id
          && buildSelectionParams().toString() === requestScope,
        onRetry: (attempt, delayMs) => {
          owner.retryNote = busyReadRetryMessage(attempt, delayMs);
          if (state.selectedStorageViewRuntimeId !== view.id) return;
          if (state.selectedSlot === slot.slot_index) renderDetail();
          if (state.hoveredSlot === slot.slot_index) refreshHoveredTooltip();
        },
      });
      if (!settleSmartRead(cacheKey, owner, payload)) return;
    } catch (error) {
      if (!settleSmartRead(cacheKey, owner, null, error)) return;
    }

    const paint = () => {
      if (requestScope === null || state.storageViewsOutdated || state.selectedStorageViewRuntimeId !== view.id
        || buildSelectionParams().toString() !== requestScope) return;
      if (state.selectedSlot === slot.slot_index) renderDetail();
      if (state.hoveredSlot === slot.slot_index) refreshHoveredTooltip();
      const liveSlot = getLiveBackedStorageViewSlot(view, slot);
      refreshGridTileAriaLabel(slot.slot_index, liveSlot ? slotAccessibleName(liveSlot) : buildStorageViewRuntimeTooltip(slot, view));
      if (state.heatmap.enabled) refreshHeatmapTileOverlays();
    };
    paint();
    const entry = state.smartSummaries[cacheKey];
    payload?.pickup?.then((next) => {
      if (next === undefined && state.smartSummaries[cacheKey] === entry) entry.requestedAt = 0;
      else if (next && settleSmartRead(cacheKey, entry, { ...next, polledAt: entry.requestedAt })) paint();
    });
  }

  function formatRefreshInterval(seconds) {
    switch (seconds) {
      case 15:
        return "15 sec";
      case 30:
        return "30 sec";
      case 60:
        return "1 min";
      case 300:
        return "5 min";
      default:
        return seconds > 0 && seconds % 60 === 0 ? `${seconds / 60} min` : `${seconds} sec`;
    }
  }

  function autoRefreshPauseReason() {
    if (typeof document !== "undefined" && document.visibilityState !== "visible") {
      return "hidden";
    }
    if (mappingEditorHasUnsavedChanges()) {
      return "mapping";
    }
    return null;
  }

  function handleAutoRefreshVisibilityChange() {
    if (document.visibilityState !== "visible") {
      cancelAutoRefreshTimer();
      renderTimingSurfaces();
      return;
    }
    scheduleAutoRefresh(0);
  }

  async function requestManualRefresh() {
    if (
      mappingEditorHasUnsavedChanges()
      && !(await confirmActionDialog("Refresh with unsaved changes?", "Refresh now? Unsaved changes for this bay may be lost if its disk changes.", "Refresh anyway", refreshButton))
    ) {
      setNotice("Refresh canceled. Your unsaved changes were kept.");
      return false;
    }
    showLightNotice(null);
    await refreshSnapshot(true, "manual-refresh");
    return true;
  }

  function cancelAutoRefreshTimer() {
    if (state.timerId) {
      window.clearTimeout(state.timerId);
      state.timerId = null;
    }
    state.timerScheduledAt = 0;
    state.timerDueAt = 0;
    state.timerDelayMs = 0;
    renderTimingSurfaces();
  }

  function scheduleAutoRefresh(delayMs = state.refreshIntervalSeconds * 1000) {
    cancelAutoRefreshTimer();
    for (const task of Object.values(state.busySmartReads || {})) task.resume();
    if (state.snapshotMode || !state.autoRefresh) {
      return;
    }
    if (autoRefreshPauseReason()) {
      renderTimingSurfaces();
      ensureTimingTick();
      return;
    }
    const interval = Number.isFinite(delayMs) ? delayMs : state.refreshIntervalSeconds * 1000;
    const waitMs = Math.max(1000, globalThis.inventoryRefreshDelay?.(state, interval) ?? interval);
    state.timerScheduledAt = Date.now();
    state.timerDueAt = state.timerScheduledAt + waitMs;
    state.timerDelayMs = waitMs;
    renderTimingSurfaces();
    ensureTimingTick();
    state.timerId = window.setTimeout(async () => {
      state.timerId = null;
      state.timerScheduledAt = 0;
      state.timerDueAt = 0;
      state.timerDelayMs = 0;
      renderTimingSurfaces();
      if (autoRefreshPauseReason()) {
        scheduleAutoRefresh();
        return;
      }
      // A refresh during a write bumps the epoch and would drop the write's
      // outcome, so wait for in-flight writes as well as reads. Writes left
      // stale by a manual refresh or scope change do not hold the new scope.
      if (state.refreshesInFlight > 0
        || Object.values(state.mutationsInFlight || {}).some(mutationContextIsCurrent)) {
        scheduleAutoRefresh();
        return;
      }
      await refreshSnapshot(false, "auto-refresh");
    }, waitMs);
  }

  document.getElementById("storage-view-runtime-retry")?.addEventListener("click", () => {
    void fetchStorageViewRuntime(state.writePolicy?.mode !== "read_only", false);
  });

  bindDelegatedGridInteractions();
  bindDelegatedGridKeyboardNavigation();
  if (typeof ResizeObserver === "function") {
    const shellResizeObserver = new ResizeObserver(scheduleStateChipPlacement);
    shellResizeObserver.observe(grid);
    if (chassisShell) shellResizeObserver.observe(chassisShell);
  }

  searchBox.addEventListener("input", (event) => {
    state.search = event.target.value.trim().toLowerCase();
    refreshGridFilterState({ autoSelect: true });
  });
  searchBox.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.search) {
      event.preventDefault();
      clearSearch();
    }
  });
  if (searchClearButton) {
    searchClearButton.addEventListener("click", clearSearch);
  }

  refreshButton.addEventListener("click", () => {
    void requestManualRefresh();
  });
  if (demoSystems) {
    const restoreSystem = () => showOfflineSystem(demoSystems.has(window.location.hash.slice(1))
      ? window.location.hash.slice(1) : bootstrap.snapshot.selected_system_id);
    window.addEventListener("hashchange", restoreSystem);
    restoreSystem();
  }
  if (systemSelect) {
    systemSelect.addEventListener("change", async (event) => {
      syncSelectTitle(systemSelect);
      const nextSystemId = event.target.value || null;
      if (state.snapshotMode) {
        if (demoSystems?.has(nextSystemId)) {
          window.location.hash = nextSystemId;
          showOfflineSystem(nextSystemId);
        }
        return;
      }
      if (nextSystemId !== state.selectedSystemId && !confirmMappingDraftDiscard()) {
        renderSelectors();
        return;
      }
      const previousEstimateBasisKey = snapshotExportEstimateBasisKey();
      closeEnclosureAliasEditor(false);
      if (nextSystemId === state.selectedSystemId) return;
      invalidateSmartRequests();
      state.selectionEpoch = (state.selectionEpoch || 0) + 1;
      state.storageViewsRuntimeRequestToken += 1;
      state.storageViewsRuntimeError = null;
      state.selectedSystemId = nextSystemId;
      state.selectedEnclosureId = null;
      state.storageViewsRuntime = {
        system_id: state.selectedSystemId,
        system_label: getSelectedSystemOption()?.label || state.selectedSystemId,
        views: [],
      };
      state.storageViewsRuntimeLoading = true;
      state.selectedStorageViewRuntimeId = "";
      state.pendingDefaultSelection = true;
      invalidateSnapshotExportEstimateIfBasisChanged(previousEstimateBasisKey);
      resetHeatmapHistoryCache();
      resetSasFabricData();
      clearSelectedSlot();
      applyReusableSnapshot(state.selectedSystemId, null);
      renderAll();
      await refreshSnapshot(false, "system-switch");
      queueIdentifyVerify("system-switch");
    });
  }
  if (enclosureSelect) {
    enclosureSelect.addEventListener("change", async (event) => {
      syncSelectTitle(enclosureSelect);
      const rawValue = event.target.value || "";
      const currentValue = state.selectedStorageViewRuntimeId
        ? `view:${state.selectedStorageViewRuntimeId}`
        : (currentLiveEnclosureId() ? `enclosure:${currentLiveEnclosureId()}` : "");
      if (rawValue !== currentValue && !confirmMappingDraftDiscard()) {
        renderSelectors();
        return;
      }
      if (rawValue.startsWith("view:")
        && (state.storageViewsOutdated || state.storageViewsRuntimeLoading || state.storageViewsRuntimeError)) {
        renderSelectors();
        return;
      }
      if (rawValue === currentValue) return;
      state.pendingDefaultSelection = false;
      // A view keeps the bays on screen, so SMART reads that are waiting or running stay valid (#1999).
      if (!rawValue.startsWith("view:")) invalidateSmartRequests();
      state.selectionEpoch = (state.selectionEpoch || 0) + 1;
      const previousEstimateBasisKey = snapshotExportEstimateBasisKey();
      closeEnclosureAliasEditor(false);
      clearSelectedSlot();
      resetHeatmapHistoryCache();
      if (rawValue.startsWith("view:")) {
        state.selectedStorageViewRuntimeId = rawValue.slice("view:".length);
        state.selectedEnclosureId = currentLiveEnclosureId();
        invalidateSnapshotExportEstimateIfBasisChanged(previousEstimateBasisKey);
        renderAll();
        syncLocation();
        ensureHeatmapData();
        return;
      }
      if (state.snapshotMode) {
        state.selectedStorageViewRuntimeId = "";
        const selectedEnclosureId = rawValue.startsWith("enclosure:")
          ? rawValue.slice("enclosure:".length)
          : (rawValue || state.snapshot.selected_enclosure_id || null);
        if (demoSystems) {
          const fabric = demoSystems.get(state.selectedSystemId)?.preloadedSasFabric;
          resetSasFabricData();
          state.sasFabric.data = fabric?.selected_enclosure_id === selectedEnclosureId ? fabric : null;
        }
        if (selectedEnclosureId && !applyPreloadedSnapshotForEnclosureId(selectedEnclosureId)) {
          state.selectedEnclosureId = selectedEnclosureId;
        }
        invalidateSnapshotExportEstimateIfBasisChanged(previousEstimateBasisKey);
        renderAll();
        syncLocation();
        ensureHeatmapData();
        return;
      }
      state.selectedStorageViewRuntimeId = "";
      state.selectedEnclosureId = rawValue.startsWith("enclosure:") ? rawValue.slice("enclosure:".length) : (rawValue || null);
      invalidateSnapshotExportEstimateIfBasisChanged(previousEstimateBasisKey);
      state.storageViewsRuntimeRequestToken += 1;
      state.storageViewsRuntimeError = null;
      state.storageViewsRuntimeLoading = true;
      resetSasFabricData();
      applyReusableSnapshot(state.selectedSystemId, state.selectedEnclosureId);
      renderAll();
      await refreshSnapshot(false, "enclosure-switch");
      queueIdentifyVerify("enclosure-switch");
    });
  }
  if (enclosureAliasEditButton) {
    enclosureAliasEditButton.addEventListener("click", openEnclosureAliasEditor);
  }
  if (enclosureAliasInput) {
    enclosureAliasInput.addEventListener("input", () => {
      state.enclosureAliasEditorGeneration = (state.enclosureAliasEditorGeneration || 0) + 1;
    });
  }
  if (enclosureAliasCancel) {
    enclosureAliasCancel.addEventListener("click", () => closeEnclosureAliasEditor(true));
  }
  if (enclosureAliasClear) {
    enclosureAliasClear.addEventListener("click", () => {
      void clearEnclosureAlias();
    });
  }
  if (enclosureAliasForm) {
    enclosureAliasForm.addEventListener("submit", (event) => {
      void submitEnclosureAlias(event);
    });
    enclosureAliasForm.addEventListener("keydown", handleEnclosureAliasEditorKeydown);
  }
  if (readUiAuthForm) {
    readUiAuthForm.addEventListener("submit", (event) => {
      void submitReadUiSignIn(event);
    });
  }
  if (readUiAuthSignOut) {
    readUiAuthSignOut.addEventListener("click", signOutReadUi);
  }
  if (enclosureFace) {
    enclosureFace.addEventListener("click", (event) => {
      if (event.target.closest(".slot-tile")) {
        return;
      }
      clearSelectedSlot();
    });
  }
  autoRefreshToggle.addEventListener("change", (event) => {
    state.autoRefresh = event.target.checked;
    scheduleAutoRefresh();
    renderRefreshControls();
  });
  refreshIntervalSelect.addEventListener("change", (event) => {
    const selected = Number(event.target.value);
    state.refreshIntervalSeconds = refreshIntervalOptions.includes(selected) ? selected : 30;
    renderRefreshControls();
    renderStatus();
    scheduleAutoRefresh();
    setNotice(`Auto-refresh interval set to ${formatRefreshInterval(state.refreshIntervalSeconds)}.`);
  });
  if (upgradeNoticeDismiss) {
    upgradeNoticeDismiss.addEventListener("click", () => {
      void dismissUpgradeNotice();
    });
  }
  mappingForm.addEventListener("submit", saveMapping);
  mappingForm.addEventListener("input", markMappingFormDirty);
  mappingForm.addEventListener("change", markMappingFormDirty);
  clearMappingButton.addEventListener("click", clearMapping);
  prefillMappingButton.addEventListener("click", prefillMapping);
  detailSmartNote.addEventListener("click", (event) => {
    if (event.target?.closest?.("#detail-smart-retry-button")) retryDetailSmartSummary();
  });
  if (exportMappingsButton) {
    exportMappingsButton.addEventListener("click", exportMappings);
  }
  if (importMappingsButton && mappingImportFile) {
    importMappingsButton.addEventListener("click", () => mappingImportFile.click());
    mappingImportFile.addEventListener("change", (event) => {
      const [file] = event.target.files || [];
      if (!file) return;
      importMappingsFromFile(file);
    });
  }
  if (exportSnapshotButton) {
    exportSnapshotButton.addEventListener("click", openSnapshotExportDialog);
  }
  if (exportSnapshotCancel) {
    exportSnapshotCancel.addEventListener("click", closeSnapshotExportDialog);
  }
  if (exportSnapshotConfirm) {
    exportSnapshotConfirm.addEventListener("click", () => {
      void exportEnclosureSnapshot();
    });
  }
  if (exportEstimateRetry) {
    exportEstimateRetry.addEventListener("click", () => { void refreshSnapshotExportEstimate(); });
  }
  if (exportRedactToggle) {
    exportRedactToggle.addEventListener("change", (event) => {
      const previousEstimateBasisKey = snapshotExportEstimateBasisKey();
      state.export.redactSensitive = Boolean(event.target.checked);
      invalidateSnapshotExportEstimateIfBasisChanged(previousEstimateBasisKey);
      persistExportUiPreferences();
      syncSnapshotExportDialog();
      void refreshSnapshotExportEstimate();
    });
  }
  if (exportPackagingSelect) {
    exportPackagingSelect.addEventListener("change", (event) => {
      state.export.packaging = event.target.value === "zip"
        ? "zip"
        : event.target.value === "html"
          ? "html"
          : "auto";
      persistExportUiPreferences();
      if (updateSnapshotExportEstimateSelectionFromCache()) {
        syncSnapshotExportDialog();
      } else {
        syncSnapshotExportDialog();
        void refreshSnapshotExportEstimate();
      }
    });
  }
  if (exportAllowOversizeToggle) {
    exportAllowOversizeToggle.addEventListener("change", (event) => {
      state.export.allowOversize = Boolean(event.target.checked);
      persistExportUiPreferences();
      if (updateSnapshotExportEstimateSelectionFromCache()) {
        syncSnapshotExportDialog();
      } else {
        syncSnapshotExportDialog();
        void refreshSnapshotExportEstimate();
      }
    });
  }
  if (exportIncludeEnclosuresToggle) {
    exportIncludeEnclosuresToggle.addEventListener("change", (event) => {
      const previousEstimateBasisKey = snapshotExportEstimateBasisKey();
      state.export.includeLiveEnclosures = Boolean(event.target.checked);
      state.export.enclosureSelectionExpanded = state.export.includeLiveEnclosures;
      if (state.export.includeLiveEnclosures && selectedExportEnclosureIds().length <= 1) {
        state.export.selectedEnclosureIds = exportableLiveEnclosures().map((enclosure) => enclosure.id).filter(Boolean);
      }
      invalidateSnapshotExportEstimateIfBasisChanged(previousEstimateBasisKey);
      syncSnapshotExportDialog();
      void refreshSnapshotExportEstimate();
    });
  }
  if (exportEnclosureSelection) {
    exportEnclosureSelection.addEventListener("change", (event) => {
      const input = event.target.closest("[data-export-enclosure-id]");
      if (!input) {
        return;
      }
      const previousEstimateBasisKey = snapshotExportEstimateBasisKey();
      const enclosureId = input.dataset.exportEnclosureId || "";
      const selectedIds = new Set(selectedExportEnclosureIds());
      if (input.checked) {
        selectedIds.add(enclosureId);
      } else {
        selectedIds.delete(enclosureId);
      }
      const currentId = currentLiveEnclosureId();
      if (currentId) {
        selectedIds.add(currentId);
      }
      state.export.selectedEnclosureIds = [...selectedIds];
      state.export.includeLiveEnclosures = state.export.selectedEnclosureIds.length > 1;
      invalidateSnapshotExportEstimateIfBasisChanged(previousEstimateBasisKey);
      syncSnapshotExportDialog();
      void refreshSnapshotExportEstimate();
    });
  }
  if (exportIncludeViewsToggle) {
    exportIncludeViewsToggle.addEventListener("change", (event) => {
      const previousEstimateBasisKey = snapshotExportEstimateBasisKey();
      state.export.includeStorageViews = Boolean(event.target.checked);
      state.export.viewSelectionExpanded = state.export.includeStorageViews;
      if (state.export.includeStorageViews && !state.export.selectedStorageViewIds.length) {
        state.export.selectedStorageViewIds = exportableStorageViews().map((view) => view.id).filter(Boolean);
      }
      invalidateSnapshotExportEstimateIfBasisChanged(previousEstimateBasisKey);
      syncSnapshotExportDialog();
      void refreshSnapshotExportEstimate();
    });
  }
  if (exportViewSelection) {
    exportViewSelection.addEventListener("change", (event) => {
      const input = event.target.closest("[data-export-storage-view-id]");
      if (!input) {
        return;
      }
      const previousEstimateBasisKey = snapshotExportEstimateBasisKey();
      const viewId = input.dataset.exportStorageViewId || "";
      const selectedIds = new Set(selectedExportStorageViewIds());
      if (input.checked) {
        selectedIds.add(viewId);
      } else {
        selectedIds.delete(viewId);
      }
      state.export.selectedStorageViewIds = [...selectedIds];
      state.export.includeStorageViews = state.export.selectedStorageViewIds.length > 0;
      invalidateSnapshotExportEstimateIfBasisChanged(previousEstimateBasisKey);
      syncSnapshotExportDialog();
      void refreshSnapshotExportEstimate();
    });
  }
  if (exportSnapshotDialog) {
    exportSnapshotDialog.addEventListener("cancel", (event) => {
      event.preventDefault();
      closeSnapshotExportDialog();
    });
  }
  if (platformDetailsToggleButton) {
    platformDetailsToggleButton.addEventListener("click", () => {
      if (!currentPlatformDetails()) {
        return;
      }
      state.platformDetails.open = !state.platformDetails.open;
      renderPlatformDetails();
      if (state.platformDetails.open && platformDetailsPanel) {
        platformDetailsPanel.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });
  }
  if (heatmapToggleButton) {
    heatmapToggleButton.addEventListener("click", () => {
      state.heatmap.enabled = !state.heatmap.enabled;
      if (!state.heatmap.enabled) {
        resetHeatmapHistoryCache();
      }
      // renderGrid renders the heat-map controls with the context it built.
      renderGrid();
      ensureHeatmapData();
    });
  }
  if (sasFabricToggleButton) {
    sasFabricToggleButton.addEventListener("click", () => {
      if (state.sasFabric.open) {
        state.sasFabric.open = false;
        renderAll();
      } else {
        openSasFabricPanel();
      }
    });
  }
  if (sasFabricShowAllButton) {
    sasFabricShowAllButton.addEventListener("click", () => {
      clearSasFabricSelection();
    });
  }
  if (sasFabricRefreshButton) {
    sasFabricRefreshButton.addEventListener("click", () => {
      state.sasFabric.open = true;
      renderAll();
      void fetchSasFabric(true, false);
    });
  }
  if (sasFabricPanel) {
    sasFabricPanel.addEventListener("click", (event) => {
      const expandButton = event.target.closest("[data-sas-fabric-expand-slots]");
      if (expandButton) {
        event.preventDefault();
        event.stopPropagation();
        toggleSasFabricSlotList(expandButton.dataset.sasFabricExpandSlots || "");
        return;
      }
      const slotButton = event.target.closest("[data-sas-fabric-slot]");
      if (slotButton) {
        const slotNumber = Number(slotButton.dataset.sasFabricSlot);
        if (Number.isInteger(slotNumber)) {
          selectSasFabricSlot(slotNumber);
        }
        return;
      }
      const traceButton = event.target.closest("[data-sas-fabric-trace]");
      if (traceButton) {
        selectSasFabricTrace(traceButton.dataset.sasFabricTrace || "");
        return;
      }
      const nodeButton = event.target.closest("[data-sas-fabric-node]");
      if (nodeButton) {
        selectSasFabricNode(nodeButton.dataset.sasFabricNode || "");
      }
    });
    sasFabricPanel.addEventListener("keydown", (event) => {
      if (
        event.key !== "Escape"
        || event.defaultPrevented
        || sasFabricEscapeClearBlocked(event)
      ) {
        return;
      }
      if (clearSasFabricSelection()) {
        event.preventDefault();
        event.stopPropagation();
      }
    });
  }
  if (heatmapMetricSelect) {
    heatmapMetricSelect.addEventListener("change", () => {
      state.heatmap.metric = heatmapMetricSelect.value || HEATMAP_DEFAULT_METRIC;
      resetHeatmapHistoryCache();
      renderGrid();
      renderHeatmapControls();
      ensureHeatmapData();
    });
  }
  if (heatmapTimeframeSelect) {
    heatmapTimeframeSelect.addEventListener("change", () => {
      const nextValue = heatmapTimeframeSelect.value;
      state.heatmap.timeframeHours = nextValue === "all" ? null : Number(nextValue) || DEFAULT_HISTORY_TIMEFRAME_HOURS;
      resetHeatmapHistoryCache();
      renderGrid();
      renderHeatmapControls();
      ensureHeatmapData();
    });
  }
  if (heatmapPlaybackSelect) {
    heatmapPlaybackSelect.addEventListener("change", () => {
      state.heatmap.historyMode = heatmapPlaybackSelect.value === HEATMAP_HISTORY_MODE_TIMELINE
        ? HEATMAP_HISTORY_MODE_TIMELINE
        : HEATMAP_HISTORY_MODE_CURRENT;
      state.heatmap.playbackIndex = null;
      renderGrid();
      renderHeatmapControls();
      ensureHeatmapData();
    });
  }
  if (heatmapScrubSlider) {
    heatmapScrubSlider.addEventListener("input", () => {
      const nextIndex = Number(heatmapScrubSlider.value);
      state.heatmap.playbackIndex = Number.isInteger(nextIndex) ? nextIndex : null;
      scheduleHeatmapTileOverlayRefresh();
    });
  }
  if (heatmapScaleSlider) {
    heatmapScaleSlider.addEventListener("input", () => {
      state.heatmap.sensitivity = normalizeHeatmapScaleSensitivity(heatmapScaleSlider.value);
      scheduleHeatmapTileOverlayRefresh();
    });
  }
  document.getElementById("history-retry-button")?.addEventListener("click", () => {
    void loadHistoryForSelectedSlot(true);
  });
  if (historyCloseButton) {
    historyCloseButton.addEventListener("click", () => {
      state.history.panelOpen = false;
      renderHistoryPanel();
      if (historyToggleButton?.isConnected) historyToggleButton.focus({ preventScroll: true });
    });
  }
  if (historyToggleButton) {
    historyToggleButton.addEventListener("click", () => {
      if (!Number.isInteger(state.selectedSlot) || !isHistoryAvailable()) {
        return;
      }
      state.history.panelOpen = !state.history.panelOpen;
      renderHistoryPanel();
      if (state.history.panelOpen) {
        if (detailHistoryPanel) {
          detailHistoryPanel.scrollIntoView({ behavior: "smooth", block: "start" });
        }
        void loadHistoryForSelectedSlot(false);
      }
    });
  }
  if (historyTimeframeSelect) {
    historyTimeframeSelect.addEventListener("change", () => {
      const nextValue = historyTimeframeSelect.value;
      state.history.timeframeHours = nextValue === "all" ? null : Number(nextValue) || DEFAULT_HISTORY_TIMEFRAME_HOURS;
      persistHistoryUiPreferences();
      renderHistoryPanel();
      if (state.history.panelOpen && Number.isInteger(state.selectedSlot) && !state.snapshotMode && isHistoryAvailable()) {
        void loadHistoryForSelectedSlot(true);
      }
    });
  }
  historyIoModeButtons.forEach((button) => {
    button.addEventListener("click", () => {
      const nextMode = button.dataset.historyIoMode === "average" ? "average" : "total";
      if (state.history.ioChartMode === nextMode) {
        return;
      }
      state.history.ioChartMode = nextMode;
      persistHistoryUiPreferences();
      renderHistoryPanel();
    });
  });

  document.querySelectorAll("[data-led-action]").forEach((button) => {
    button.addEventListener("click", () => sendLedAction(button.dataset.ledAction));
  });

  diskInventorySyncButtons.forEach((button) => {
    button.addEventListener("click", () => handleDiskInventorySyncClick(button.dataset.diskInventorySyncMode));
  });

  rememberReusableSnapshot(state.snapshot);
  renderAll();
  renderWritePolicyNotice();
  syncWritePolicyControls();
  renderReadUiAuth();
  renderUpgradeNotice();
  renderHeatmapControls();
  ensureHeatmapData();
  renderUiPerfPanel();
  scrollInitiallySelectedBayIntoView();
  if (state.snapshotMode) {
    setStatus("Offline copy. Live actions are off.");
  }
  void fetchStorageViewRuntime(false, true);
  void refreshHistoryStatus(true);
  scheduleReleaseNoteRefresh();
  scheduleSmartPrefetch();
  scheduleAutoRefresh();
  queueIdentifyVerify("startup");
})();
