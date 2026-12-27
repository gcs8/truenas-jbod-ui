(function () {
  const bootstrap = window.SAS_FABRIC_BOOTSTRAP || {};
  const uiShared = window.TnjUiShared;
  // Shared deadline for one SMART summary read (#1161, #1950).
  const SMART_SUMMARY_REQUEST_TIMEOUT_MS = uiShared.SMART_SUMMARY_REQUEST_TIMEOUT_MS;
  const modeIds = new Set(["lanes", "impact", "trace", "disk", "topology"]);
  // The Topology mode is drawn by sas_fabric_topology.js (#937); same copy on every platform.
  const topologyModeCopy = {
    title: "Topology",
    subtitle: "Wiring diagram from the host down to the bays. Hover or focus anything to trace its path; click or Enter pins it; Esc clears.",
  };
  const modeCopy = {
    lanes: {
      title: "Storage Lanes",
      subtitle: "Each storage source in its own lane: paths, enclosures or views, and the bays behind them.",
    },
    impact: {
      title: "Impact Map",
      subtitle: "Start from a path, especially a degraded one, and see which bays, pools and vdevs it carries.",
    },
    trace: {
      title: "Physical Trace",
      subtitle: "Follow the selected component or bay through host, source, path, enclosure or view, pool, and disk layers.",
    },
    disk: {
      title: "Disk Path",
      subtitle: "Pick a bay to follow it from host to source, enclosure or view, pool, vdev and disk.",
    },
  };
  const coreModeCopy = {
    lanes: {
      title: "Storage Lanes",
      subtitle: "Each HBA in its own lane: paths, expanders, enclosures and the bays behind them.",
    },
    impact: {
      title: "Impact Map",
      subtitle: "Start from a path, especially a degraded one, and see which bays, pools and vdevs it carries.",
    },
    trace: {
      title: "Physical Trace",
      subtitle: "Follow the selected component or bay through the host, HBA, path, expander, enclosure, and disk layers.",
    },
    disk: {
      title: "Disk Path",
      subtitle: "Pick a bay to follow each controller path from host to HBA, SAS link, expander, enclosure and disk.",
    },
  };

  // Storage Fabric reads cached inventory stale-while-revalidate (#1158). Just
  // past the short snapshot/source cache TTL the API answers "stale-hit" and
  // refreshes in the background. Evidence whose inventory snapshot was read
  // within this window is a normal revalidation, not retained evidence: three
  // configured refresh intervals, at least 5 and at most 15 minutes. Older
  // evidence, evidence without a usable timestamp, and trusted-fallback keep
  // the STALE tone.
  const FABRIC_REFRESHING_WINDOW_MIN_SECONDS = 300;
  const FABRIC_REFRESHING_WINDOW_MAX_SECONDS = 900;
  const FABRIC_REFRESHING_WINDOW_INTERVALS = 3;
  // Tolerated browser-versus-server clock difference before a future timestamp
  // stops counting as fresh evidence.
  const FABRIC_EVIDENCE_CLOCK_SKEW_SECONDS = 120;
  // After a stale-hit, read once more after this delay to pick up the
  // background refresh. One refetch per user-driven load, never a loop.
  const FABRIC_STALE_REFETCH_DELAY_MS = 15000;

  const initialMode = new URLSearchParams(window.location.search).get("mode");
  const state = {
    offline: bootstrap.offline === true,
    snapshot: bootstrap.snapshot || { systems: [], enclosures: [], slots: [] },
    fabric: bootstrap.fabric || null,
    selectedSystemId: bootstrap.systemId || bootstrap.snapshot?.selected_system_id || null,
    selectedEnclosureId: bootstrap.enclosureId || bootstrap.snapshot?.selected_enclosure_id || null,
    selectedTraceId: null,
    selectedNodeId: null,
    selectedDiskTraceId: null,
    selectionTrail: [],
    expandedSlotLists: {},
    diagnosticTables: {},
    diagnosticPayloads: {},
    openEvidencePanels: new Set(),
    smartSummaries: {},
    smartRequests: {},
    aliasEditObjectId: null,
    aliasDraft: null,
    aliasEditGeneration: 0,
    fabricScopeReady: Boolean(bootstrap.fabric),
    writePolicy: normalizeFabricWritePolicy(bootstrap.writePolicy),
    writeAuthorization: null,
    writeAuthPending: false,
    writeAuthRequestToken: 0,
    mode: modeIds.has(initialMode) ? initialMode : "lanes",
    loading: false,
    error: null,
    loadError: null,
    retryMessage: null,
    refreshRequestToken: 0,
    staleRefetchTimer: null,
    staleAgeTimer: null,
    pageHidden: false,
  };

  const elements = {
    systemSelect: document.getElementById("fabric-system-select"),
    enclosureSelect: document.getElementById("fabric-enclosure-select"),
    refreshButton: document.getElementById("fabric-refresh-button"),
    pageEyebrow: document.getElementById("fabric-page-eyebrow"),
    pageSummary: document.getElementById("fabric-page-summary"),
    apiChip: document.getElementById("fabric-api-chip"),
    statusText: document.getElementById("fabric-status-text"),
    writePolicyNotice: document.getElementById("fabric-write-policy-notice"),
    authPanel: document.getElementById("fabric-read-ui-auth-panel"),
    authForm: document.getElementById("fabric-read-ui-auth-form"),
    authUsername: document.getElementById("fabric-read-ui-auth-username"),
    authPassword: document.getElementById("fabric-read-ui-auth-password"),
    authSubmit: document.getElementById("fabric-read-ui-auth-submit"),
    authSignOut: document.getElementById("fabric-read-ui-auth-sign-out"),
    authStatus: document.getElementById("fabric-read-ui-auth-status"),
    lastUpdated: document.getElementById("fabric-last-updated"),
    backLinks: Array.from(document.querySelectorAll("[data-fabric-back-link]")),
    summaryControllers: document.getElementById("fabric-summary-controllers"),
    summaryPaths: document.getElementById("fabric-summary-paths"),
    summaryExpanders: document.getElementById("fabric-summary-expanders"),
    summaryEnclosures: document.getElementById("fabric-summary-enclosures"),
    summaryTraces: document.getElementById("fabric-summary-traces"),
    summaryLinks: document.getElementById("fabric-summary-links"),
    warningList: document.getElementById("fabric-warning-list"),
    focusStrip: document.getElementById("fabric-focus-strip"),
    mapTitle: document.getElementById("fabric-map-title"),
    mapSubtitle: document.getElementById("fabric-map-subtitle"),
    mapPanel: document.getElementById("fabric-map-panel"),
    inspectorTitle: document.getElementById("fabric-inspector-title"),
    inspectorBody: document.getElementById("fabric-inspector-body"),
    modeButtons: Array.from(document.querySelectorAll("[data-fabric-mode]")),
    topologySearchRow: document.getElementById("fabric-topology-search-row"),
    topologySearch: document.getElementById("fabric-topology-search"),
    topologySearchStatus: document.getElementById("fabric-topology-search-status"),
  };

  function list(value) {
    return Array.isArray(value) ? value : [];
  }

  function normalizeFabricWritePolicy(raw) {
    return uiShared.normalizeWritePolicy(raw);
  }

  function syncFabricWritePolicyFromSnapshot(snapshot) {
    const policy = uiShared.resolveSnapshotWritePolicy(snapshot, state.writeAuthorization);
    if (!policy) return false;
    state.writePolicy = policy;
    document.body?.classList?.toggle("read-only-display", policy.mode === "read_only");
    return true;
  }

  function fabricWritePolicyAllowsWrites() {
    return state.writePolicy?.enabled !== false;
  }

  function fabricWritePolicyReason() {
    return state.writePolicy?.reason || "Writes are disabled for this deployment.";
  }

  function encodeFabricBasicAuthorization(username, password) {
    return uiShared.encodeBasicAuthorization(username, password);
  }

  function readUiAuthenticatedHeaders(url, headers = {}) {
    return uiShared.buildAuthenticatedHeaders(url, headers, state.writePolicy, state.writeAuthorization, "Sign in to enable this write.", window.location);
  }

  function clearFabricAuthorization() {
    state.writeAuthRequestToken = (state.writeAuthRequestToken || 0) + 1;
    state.writeAuthPending = false;
    state.writeAuthorization = null;
    if (elements.authUsername) {
      elements.authUsername.value = "";
    }
    if (elements.authPassword) {
      elements.authPassword.value = "";
    }
  }

  function renderFabricReadUiAuth() {
    if (!elements.authPanel) {
      return;
    }
    const available = state.writePolicy?.mode === "basic";
    elements.authPanel.classList.toggle("hidden", !available);
    if (!available) {
      return;
    }
    const signedIn = Boolean(state.writeAuthorization);
    elements.authForm?.classList.toggle("hidden", signedIn);
    elements.authSignOut?.classList.toggle("hidden", !signedIn);
    if (elements.authUsername) elements.authUsername.disabled = state.writeAuthPending;
    if (elements.authPassword) elements.authPassword.disabled = state.writeAuthPending;
    if (elements.authSubmit) elements.authSubmit.disabled = state.writeAuthPending;
    if (elements.authStatus) {
      if (state.writeAuthPending) {
        elements.authStatus.textContent = "Checking credentials...";
      } else if (signedIn && fabricWritePolicyAllowsWrites()) {
        elements.authStatus.textContent = "Signed in. Renaming is enabled until you reload or sign out.";
      } else if (signedIn) {
        elements.authStatus.textContent = `Signed in, but writes are blocked. ${fabricWritePolicyReason()}`;
      } else {
        elements.authStatus.textContent = "Sign in to rename items. You stay signed in until you reload this page.";
      }
    }
  }

  async function submitFabricReadUiSignIn(event) {
    event?.preventDefault();
    if (state.writePolicy?.mode !== "basic" || state.writeAuthPending) {
      return;
    }
    const username = elements.authUsername?.value || "";
    const password = elements.authPassword?.value || "";
    if (!username || !password) {
      state.error = "Enter both the write username and password.";
      render();
      return;
    }
    state.writeAuthorization = encodeFabricBasicAuthorization(username, password);
    if (elements.authPassword) elements.authPassword.value = "";
    state.writeAuthPending = true;
    const requestToken = (state.writeAuthRequestToken || 0) + 1;
    state.writeAuthRequestToken = requestToken;
    renderFabricReadUiAuth();
    try {
      await fetchJson(appUrl("/api/read-ui/auth/verify"), { readUiAuth: true });
      if (requestToken !== state.writeAuthRequestToken) {
        return;
      }
      state.writePolicy = { enabled: true, mode: "basic", publicOrigin: state.writePolicy?.publicOrigin || "", reason: "" };
      state.error = null;
    } catch (error) {
      if (requestToken !== state.writeAuthRequestToken) {
        return;
      }
      clearFabricAuthorization();
      const reason = error?.message || "Write sign-in failed.";
      state.writePolicy = { enabled: false, mode: "basic", publicOrigin: state.writePolicy?.publicOrigin || "", reason };
      state.error = reason;
    } finally {
      if (requestToken === state.writeAuthRequestToken) {
        state.writeAuthPending = false;
      }
      render();
    }
  }

  function signOutFabricReadUi() {
    clearFabricAuthorization();
    state.writePolicy = {
      enabled: false,
      mode: "basic",
      publicOrigin: state.writePolicy?.publicOrigin || "",
      reason: "Sign in to enable mapping, LED, and alias changes.",
    };
    state.error = null;
    render();
  }

  function matchesFabricScope(snapshot, fabric, systemId, enclosureId) {
    const validShelf = enclosureId === null
      ? Array.isArray(snapshot?.enclosures) && snapshot.enclosures.length === 0
      : typeof enclosureId === "string" && enclosureId.trim() !== "";
    return validShelf && typeof systemId === "string" && systemId.trim() !== ""
      && snapshot?.selected_system_id === systemId
      && snapshot.selected_enclosure_id === enclosureId
      && fabric?.system_id === systemId
      && fabric.selected_enclosure_id === enclosureId;
  }

  function fabricScopeIsCurrent(requireReady = true) {
    return (!requireReady || (state.fabricScopeReady && !state.loading))
      && matchesFabricScope(state.snapshot, state.fabric, state.selectedSystemId, state.selectedEnclosureId);
  }

  function fabricAliasWriteAttributes() {
    if (!fabricScopeIsCurrent()) {
      return ' disabled title="Refresh the selected Storage Fabric scope before editing names."';
    }
    if (fabricWritePolicyAllowsWrites()) {
      return "";
    }
    return ' disabled aria-describedby="fabric-write-policy-notice"';
  }

  function fabricWriteBlockedByPolicy() {
    if (fabricWritePolicyAllowsWrites()) {
      return false;
    }
    state.error = fabricWritePolicyReason();
    return true;
  }

  function handleFabricWriteRejection(error) {
    const outcome = uiShared.applyWriteRejection(error, state.writePolicy, clearFabricAuthorization);
    if (!outcome.handled) return false;
    if (outcome.policy) state.writePolicy = outcome.policy;
    state.error = outcome.message;
    return true;
  }

  function renderFabricWritePolicyNotice() {
    if (!elements.writePolicyNotice) {
      return;
    }
    if (fabricWritePolicyAllowsWrites()) {
      elements.writePolicyNotice.textContent = "";
      elements.writePolicyNotice.classList.add("hidden");
      return;
    }
    elements.writePolicyNotice.textContent = fabricWritePolicyReason();
    elements.writePolicyNotice.classList.remove("hidden");
  }

  function setSelectOptionsIfChanged(select, optionsHtml) {
    if (!select || select.innerHTML === optionsHtml) {
      return false;
    }
    select.innerHTML = optionsHtml;
    return true;
  }

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");
  }

  function classToken(value) {
    return String(value || "unknown").toLowerCase().replace(/[^a-z0-9_-]+/g, "-");
  }

  const KIND_LABELS = {
    host: "Host",
    controller: "Controller",
    path: "Path",
    expander: "Expander",
    "mpr-enclosure": "MPR Enclosure",
    "ses-enclosure": "SES Enclosure",
    "storage-enclosure": "Storage Enclosure",
    backplane: "Backplane",
    bay: "Bay",
    pool: "Pool",
    vdev: "Vdev",
    "host-controller": "Host Controller",
    "controller-path": "Controller Path",
    "controller-expander": "Controller Expander",
    "expander-enclosure": "Expander Enclosure",
    "path-bay": "Path Bay",
    "path-ses-enclosure": "Path SES Enclosure",
    "path-storage-enclosure": "Path Storage Enclosure",
    "ses-bay": "SES Bay",
    "backplane-bay": "Backplane Bay",
    "bay-pool": "Bay Pool",
    "pool-vdev": "Pool Vdev",
  };

  const KIND_ACRONYMS = new Set(["mpr", "ses", "sg", "hba", "ioc", "sas", "scsi", "nvme", "bmc", "ipmi", "pci", "pcie", "lun"]);

  function formatKind(kind) {
    const key = String(kind || "item");
    if (KIND_LABELS[key]) {
      return KIND_LABELS[key];
    }
    return key
      .split("-")
      .filter(Boolean)
      .map((word) => (KIND_ACRONYMS.has(word.toLowerCase())
        ? word.toUpperCase()
        : word.charAt(0).toUpperCase() + word.slice(1)))
      .join(" ");
  }

  // A bay prints the number the server labelled it with, so a profile whose
  // chassis counts from 1 (slot_number_base, the UniFi NVRs in #1068) reads
  // the same on every tab. A bay without a row counts like the others, as in app.js.
  function formatSlotLabel(slotNumber) {
    const number = Number(slotNumber);
    if (!Number.isInteger(number)) {
      return String(slotNumber).padStart(2, "0");
    }
    const label = String(slotByNumber(number)?.slot_label ?? "");
    if (/^\d+$/.test(label)) {
      return label;
    }
    const numbered = (state.snapshot?.slots || []).find((slot) => /^\d+$/.test(String(slot.slot_label ?? "")));
    const base = numbered ? Number(numbered.slot_label) - numbered.slot : Number(state.snapshot?.selected_profile?.slot_number_base);
    return String(number + (Number.isInteger(base) ? base : 0)).padStart(2, "0");
  }

  function sortedSlots(slots) {
    return Array.from(new Set(list(slots)
      .map((slot) => Number(slot))
      .filter((slot) => Number.isInteger(slot))))
      .sort((left, right) => left - right);
  }

  function naturalCompareText(left, right) {
    return String(left || "").localeCompare(String(right || ""), undefined, {
      numeric: true,
      sensitivity: "base",
    });
  }

  function finiteNumber(value) {
    const numberValue = Number(value);
    return Number.isFinite(numberValue) ? numberValue : null;
  }

  function fabricKind(fabric = state.fabric) {
    if (fabric?.raw?.fabric_kind) {
      return fabric.raw.fabric_kind;
    }
    return fabric?.platform === "core" ? "core_sas" : "unknown";
  }

  function fabricPlatformLabel(fabric = state.fabric) {
    const platform = String(fabric?.platform || state.snapshot?.selected_system_platform || "").toLowerCase();
    if (platform === "scale") {
      return "TrueNAS SCALE";
    }
    if (platform === "linux") {
      return "Linux";
    }
    if (platform === "core") {
      return "TrueNAS CORE";
    }
    if (platform === "quantastor") {
      return "Quantastor";
    }
    if (platform === "esxi") {
      return "ESXi";
    }
    if (platform === "ipmi") {
      return "BMC / IPMI";
    }
    return platform ? formatKind(platform) : "System";
  }

  function fabricViewCopy(fabric = state.fabric) {
    const platformLabel = fabricPlatformLabel(fabric);
    const cache = fabricCache(fabric);
    if (cache?.viewCopy && cache.viewCopyPlatform === platformLabel) {
      return cache.viewCopy;
    }
    const copy = buildFabricViewCopy(fabric, platformLabel);
    if (cache) {
      cache.viewCopy = copy;
      cache.viewCopyPlatform = platformLabel;
    }
    return copy;
  }

  function buildFabricViewCopy(fabric, platformLabel) {
    const modeLabels = { lanes: "Storage Lanes", impact: "Impact Map", trace: "Physical Trace", disk: "Disk Path" };
    const kind = fabricKind(fabric);
    const linuxSes = kind === "linux_ses";
    const linuxSas = linuxSes && fabric?.raw?.sas_transport_available === true;
    if (linuxSes) {
      return {
        kind: "linux_ses",
        storageFabric: true,
        eyebrow: `${platformLabel} / Storage Fabric`,
        pageSummary: linuxSas ? "Read-only Linux SAS transport, HBA, expander, PHY and SES bay evidence." : "Linux SES SG-device, enclosure, storage, and bay mapping for the selected live enclosure.",
        refresh: "Refresh Storage Fabric",
        statusBase: "STORAGE",
        unavailableMap: "No Linux SES-backed Storage Fabric map is available for this selection yet.",
        modeLabels,
        modes: {
          lanes: {
            title: "Storage Lanes",
            subtitle: linuxSas ? "Observed HBA, expander and end-device paths with SES bay mapping." : "Host, Linux SES source, SG enclosure devices, storage objects, and mapped bays aligned by enclosure path.",
          },
          impact: {
            title: "Impact Map",
            subtitle: "Show mapped SES device groups, affected slots, pools, vdevs, and trace hops.",
          },
          trace: {
            title: "Physical Trace",
            subtitle: linuxSas ? "Follow observed SAS transport hops and SES enclosure membership for the selected bay." : "Follow the selected SG device or bay through host, Linux SES source, enclosure and disk layers.",
          },
          disk: {
            title: "Disk Path",
            subtitle: "Pick a bay and render the read-only Linux SES path from host to SG enclosure and disk.",
          },
        },
        summary: {
          controllers: linuxSas ? ["HBAs", "Linux SAS transport"] : ["Sources", "Linux SES source"],
          paths: ["Storage Paths", linuxSas ? "observed block-device paths" : "SG device groups"],
          expanders: linuxSas ? ["Expanders", "sysfs PHYs and counters"] : ["Transport Detail", "not exposed"],
          enclosures: ["Enclosures", "SG enclosure objects"],
        },
        laneStages: {
          controller: linuxSas ? "HBA" : "Source",
          paths: linuxSas ? "SAS Paths" : "SES Paths",
          expanders: linuxSas ? "Expanders" : "Transport Detail",
          enclosures: "SG Enclosures",
          bays: "Mapped Bays",
        },
        hostControllerNoun: "source",
      };
    }
    if (String(kind || "").startsWith("storage_") || fabric?.raw?.fabric_domain === "storage_fabric") {
      const storageCopyByKind = {
        storage_quantastor: {
          pageSummary: "Quantastor HA-node, enclosure, pool, disk and ownership details for the selected storage view.",
          unavailableMap: "No Quantastor disk or enclosure data was found for this selection yet.",
          controllers: ["Sources", "storage system / HA node"],
          paths: ["Storage Paths", "pool, SES, or owner groups"],
          enclosures: ["Views", "Quantastor / SES objects"],
          diskLabels: {
            host: "Cluster",
            source: "HA Node",
            path: "SES / Pool Path",
            enclosure: "Storage View",
            backplane: "Bay Group",
            disk: "Disk",
          },
          modes: {
            ...modeCopy,
            lanes: {
              title: "Storage Lanes",
              subtitle: "Each Quantastor HA member in its own lane: SES paths, storage views, pool/vdev membership and mapped bays.",
            },
            trace: {
              title: "Physical Trace",
              subtitle: "Follow the selected bay through HA ownership, SES path, storage view, pool/vdev membership and disk identity.",
            },
            disk: {
              title: "Disk Path",
              subtitle: "Pick a bay to follow it from HA node to SES device, view, pool, vdev and disk.",
            },
          },
        },
        storage_esxi: {
          pageSummary: "ESXi host, controller, member, datastore, LUN and SMART details for the selected local storage view.",
          unavailableMap: "No ESXi disk or controller data was found for this selection yet.",
          controllers: ["Sources", "ESXi / vendor CLI"],
          paths: ["Storage Paths", "controller/member groups"],
          enclosures: ["Enclosures", "vendor/BMC/profile objects"],
          diskLabels: {
            host: "ESXi Host",
            source: "Controller",
            path: "Member Path",
            enclosure: "View / Enclosure",
            backplane: "Slot Group",
            disk: "Disk",
          },
          modes: {
            ...modeCopy,
            disk: {
              title: "Disk Path",
              subtitle: "Pick a bay to follow it from host to controller, member path, enclosure or profile, datastore or vdev, and disk.",
            },
          },
        },
        storage_linux: {
          pageSummary: "Linux block, NVMe, mdadm, profile, SMART and optional SES details for the selected storage view.",
          unavailableMap: "No Linux disk or enclosure data was found for this selection yet.",
          controllers: ["Sources", "Linux storage source"],
          paths: ["Storage Paths", "block, NVMe, or mdadm groups"],
          enclosures: ["Views", "profile or enclosure objects"],
          diskLabels: {
            host: "Host",
            source: "Storage Source",
            path: "Block Path",
            enclosure: "View",
            backplane: "Slot Group",
            disk: "Device",
          },
        },
        storage_scale: {
          pageSummary: "TrueNAS SCALE storage, pool, disk, Linux block and optional SES details for the selected view.",
          unavailableMap: "No TrueNAS SCALE disk or enclosure data was found for this selection yet.",
          controllers: ["Sources", "SCALE / Linux storage"],
          paths: ["Storage Paths", "pool, block, or SES groups"],
          enclosures: ["Enclosures", "middleware/profile objects"],
        },
        storage_bmc: {
          pageSummary: "BMC slot and chassis details for the selected view.",
          unavailableMap: "No BMC slot or chassis data was found for this selection yet.",
          controllers: ["Sources", "BMC / IPMI"],
          paths: ["Storage Paths", "slot inventory groups"],
          enclosures: ["Enclosures", "BMC chassis objects"],
        },
      };
      const details = storageCopyByKind[kind] || {
        pageSummary: "Storage path for the selected view.",
        unavailableMap: `No disk or enclosure data was found for ${platformLabel}.`,
        controllers: ["Sources", "reported by the platform"],
        paths: ["Storage Paths", "platform groups"],
        enclosures: ["Enclosures", "platform objects"],
      };
      return {
        kind,
        storageFabric: true,
        eyebrow: `${platformLabel} / Storage Fabric`,
        pageSummary: details.pageSummary,
        refresh: "Refresh Storage Fabric",
        statusBase: "STORAGE",
        unavailableMap: details.unavailableMap,
        modeLabels,
        modes: details.modes || modeCopy,
        diskLabels: details.diskLabels || null,
        summary: {
          controllers: details.controllers,
          paths: details.paths,
          expanders: ["Transport Detail", "as reported by the platform"],
          enclosures: details.enclosures,
        },
        laneStages: {
          controller: "Source",
          paths: "Storage Paths",
          expanders: "Transport Detail",
          enclosures: "Enclosures / Views",
          bays: "Mapped Bays",
        },
        hostControllerNoun: "source",
      };
    }
    if (kind === "linux_no_ses" || kind === "platform_unsupported" || (fabric?.available === false && fabric?.platform && fabric.platform !== "core")) {
      return {
        kind: "storage_unavailable",
        storageFabric: true,
        eyebrow: `${platformLabel} / Storage Fabric`,
        pageSummary: `Storage Fabric evidence is not available for ${platformLabel} in this snapshot.`,
        refresh: "Refresh Storage Fabric",
        statusBase: "STORAGE",
        unavailableMap: `No Storage Fabric map is available for ${platformLabel}.`,
        modeLabels,
        modes: modeCopy,
        summary: {
          controllers: ["Sources", "none found"],
          paths: ["Storage Paths", "none found"],
          expanders: ["Transport Detail", "not exposed"],
          enclosures: ["Enclosures", "platform inventory only"],
        },
        laneStages: {
          controller: "Source",
          paths: "Storage Paths",
          expanders: "Transport Detail",
          enclosures: "Enclosures / Views",
          bays: "Mapped Bays",
        },
        hostControllerNoun: "source",
      };
    }
    return {
      kind: "core_sas",
      eyebrow: "TrueNAS CORE / Storage Fabric",
      pageSummary: "Which HBA, path, expander and enclosure each bay hangs off, for the selected enclosure.",
      refresh: "Refresh Storage Fabric",
      statusBase: "STORAGE",
      unavailableMap: "No Storage Fabric map is available for this platform yet.",
      modeLabels,
      modes: coreModeCopy,
      diskLabels: {
        host: "Host",
        source: "HBA",
        path: "SAS Link",
        enclosure: "Expander / SES",
        backplane: "Backplane",
        disk: "Disk",
      },
      summary: {
        controllers: ["HBAs", "reported by the host"],
        paths: ["Paths", "active + standby"],
        expanders: ["Expanders", "SAS expanders seen"],
        enclosures: ["Enclosures", "seen by the HBA or SES"],
      },
      laneStages: {
        controller: "Controller",
        paths: "Paths",
        expanders: "Expanders",
        enclosures: "SES / MPR Enclosures",
        bays: "Impacted Bays",
      },
      hostControllerNoun: "controller",
    };
  }

  function setSummaryCardText(valueElement, label, note) {
    const card = valueElement?.closest(".summary-card");
    if (!card) {
      return;
    }
    const labelElement = card.querySelector(".summary-label");
    const noteElement = card.querySelector(".summary-note");
    if (labelElement && label) {
      labelElement.textContent = label;
    }
    if (noteElement && note) {
      noteElement.textContent = note;
    }
  }

  function hexNumber(value) {
    const text = String(value ?? "").trim();
    if (!text) {
      return null;
    }
    const parsed = Number.parseInt(text.replace(/^0x/i, ""), 16);
    return Number.isFinite(parsed) ? parsed : null;
  }

  function compareNullableNumbers(left, right) {
    const leftNumber = left ?? Number.MAX_SAFE_INTEGER;
    const rightNumber = right ?? Number.MAX_SAFE_INTEGER;
    return leftNumber - rightNumber;
  }

  function firstSlotValue(item) {
    const slots = sortedSlots(item?.related_slots || item?.slots);
    return slots.length ? slots[0] : null;
  }

  function compareFabricNodeFlow(left, right) {
    const leftRaw = left?.raw || {};
    const rightRaw = right?.raw || {};
    const levelCompare = compareNullableNumbers(finiteNumber(leftRaw.sas_level), finiteNumber(rightRaw.sas_level));
    if (levelCompare) {
      return levelCompare;
    }
    const handleCompare = compareNullableNumbers(
      hexNumber(leftRaw.enc_handle ?? leftRaw.sep_handle ?? leftRaw.dev_handle),
      hexNumber(rightRaw.enc_handle ?? rightRaw.sep_handle ?? rightRaw.dev_handle),
    );
    if (handleCompare) {
      return handleCompare;
    }
    const slotCompare = compareNullableNumbers(firstSlotValue(left), firstSlotValue(right));
    if (slotCompare) {
      return slotCompare;
    }
    return naturalCompareText(displayLabel(left) || left?.id, displayLabel(right) || right?.id);
  }

  function sortFabricNodesForLane(nodes) {
    return list(nodes).slice().sort(compareFabricNodeFlow);
  }

  function traceKindRank(traceItem) {
    const rank = {
      path: 0,
      bay: 1,
    };
    return rank[traceItem?.kind] ?? 99;
  }

  function compareFabricTraceFlow(left, right) {
    const kindCompare = traceKindRank(left) - traceKindRank(right);
    if (kindCompare !== 0) {
      return kindCompare;
    }
    const slotCompare = compareNullableNumbers(firstSlotValue(left), firstSlotValue(right));
    if (slotCompare !== 0) {
      return slotCompare;
    }
    return naturalCompareText(displayLabel(left) || left?.id, displayLabel(right) || right?.id);
  }

  function slotLayoutRows() {
    const configuredRows = list(state.snapshot?.layout_rows).length
      ? state.snapshot.layout_rows
      : state.snapshot?.selected_profile?.slot_layout;
    const normalized = list(configuredRows)
      .map((row) => list(row).map((slot) => {
        if (slot === null || slot === undefined || slot === "") {
          return null;
        }
        const slotNumber = Number(slot);
        return Number.isInteger(slotNumber) ? slotNumber : null;
      }))
      .filter((row) => row.length);
    if (normalized.length) {
      return normalized;
    }
    const rowsByIndex = new Map();
    list(state.snapshot?.slots).forEach((slot) => {
      const rowIndex = Number(slot?.row_index);
      const columnIndex = Number(slot?.column_index);
      const slotNumber = Number(slot?.slot);
      if (!Number.isInteger(rowIndex) || !Number.isInteger(columnIndex) || !Number.isInteger(slotNumber)) {
        return;
      }
      const row = rowsByIndex.get(rowIndex) || [];
      row[columnIndex] = slotNumber;
      rowsByIndex.set(rowIndex, row);
    });
    return Array.from(rowsByIndex.entries())
      .sort(([left], [right]) => left - right)
      .map(([, row]) => row.map((slot) => (Number.isInteger(slot) ? slot : null)));
  }

  function rowGroupsForLength(length) {
    const groups = list(state.snapshot?.selected_profile?.row_groups)
      .map((value) => Number(value))
      .filter((value) => Number.isInteger(value) && value > 0);
    return groups.reduce((sum, value) => sum + value, 0) === length ? groups : [length];
  }

  function splitLayoutRow(row) {
    const groups = rowGroupsForLength(row.length);
    const rowGroups = [];
    let offset = 0;
    groups.forEach((groupSize) => {
      rowGroups.push(row.slice(offset, offset + groupSize));
      offset += groupSize;
    });
    return rowGroups.filter((group) => group.length);
  }

  function formatSlots(slots, limit = 28) {
    const sorted = sortedSlots(slots);
    if (!sorted.length) {
      return "n/a";
    }
    const visible = sorted.slice(0, limit).map(formatSlotLabel).join(", ");
    return sorted.length > limit ? `${visible}, +${sorted.length - limit}` : visible;
  }

  function slotListParts(slots, { limit = 28, expandKey = "" } = {}) {
    const sorted = sortedSlots(slots);
    const expanded = Boolean(expandKey && state.expandedSlotLists[expandKey]);
    const visible = expanded ? sorted : sorted.slice(0, limit);
    return {
      sorted,
      expanded,
      labels: visible.map(formatSlotLabel).join(", "),
      overflow: sorted.length - visible.length,
      canToggle: Boolean(expandKey) && sorted.length > limit,
    };
  }

  function slotOverflowLabel(parts) {
    return parts.expanded ? "Show fewer" : `+${parts.overflow}`;
  }

  function renderSlotList(slots, options = {}) {
    const parts = slotListParts(slots, options);
    if (!parts.sorted.length) {
      return '<span class="fabric-empty-note">No mapped disks</span>';
    }
    const listAttribute = options.expandKey ? ` data-fabric-slot-list="${escapeHtml(options.expandKey)}"` : "";
    return `<span${listAttribute}>${escapeHtml(parts.labels)}</span>`;
  }

  function renderSlotOverflowToggle(slots, options = {}) {
    const parts = slotListParts(slots, options);
    if (!parts.canToggle) {
      return "";
    }
    return `<button type="button" class="fabric-overflow-button" data-fabric-expand-slots="${escapeHtml(options.expandKey)}" aria-expanded="${parts.expanded ? "true" : "false"}">${escapeHtml(slotOverflowLabel(parts))}</button>`;
  }

  function slotsForExpandKey(key) {
    const [kind, ...rest] = String(key || "").split(":");
    const id = rest.join(":");
    if (kind !== "path" || !id) {
      return [];
    }
    const path = list(state.fabric?.paths).find((item) => item.id === id);
    return sortedSlots(path?.slots || traceById(id)?.slots);
  }

  function refreshSlotList(key, toggleButton) {
    const cell = toggleButton?.closest?.("[data-fabric-slot-cell]");
    const listElement = cell?.querySelector?.("[data-fabric-slot-list]");
    if (!cell || !listElement) {
      return false;
    }
    const limit = Number(cell.dataset?.fabricSlotLimit) || 28;
    const parts = slotListParts(slotsForExpandKey(key), { limit, expandKey: key });
    listElement.textContent = parts.labels;
    toggleButton.textContent = slotOverflowLabel(parts);
    toggleButton.setAttribute("aria-expanded", parts.expanded ? "true" : "false");
    return true;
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

  function formatValue(value) {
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
        ? entries.map(([key, entryValue]) => `${key}: ${formatValue(entryValue)}`).join(", ")
        : "n/a";
    }
    return String(value);
  }

  function kvRow(label, value) {
    return `
      <div class="kv-row">
        <span>${escapeHtml(label)}</span>
        <strong>${escapeHtml(formatValue(value))}</strong>
      </div>
    `;
  }

  // A metric the producer lists in `not_read` was not read: say so, never omit it or show 0.
  function metricRows(metrics, labels = {}) {
    const notRead = new Set(list(metrics?.not_read));
    return Object.entries(metrics || {})
      .filter(([key, value]) => notRead.has(key) || (value !== null && value !== undefined && value !== "" && !Array.isArray(value)))
      .slice(0, 10)
      .map(([key, value]) => kvRow(labels[key] || key.replace(/_/g, " "), (
        notRead.has(key) ? "not read" : key === "kernel_diagnostics" ? diagnosticSummary(value) : value
      )))
      .join("");
  }

  function metricNotRead(node, key) {
    return list(node?.metrics?.not_read).includes(key);
  }

  function evidenceChips(values) {
    const chips = list(values)
      .filter(Boolean)
      .map((value) => `<span class="fabric-evidence-chip">${escapeHtml(formatValue(value))}</span>`)
      .join("");
    return chips || '<span class="fabric-empty-note">No source evidence listed.</span>';
  }

  function inspectorFact(label, value, { tone = "", wide = false } = {}) {
    const formatted = formatValue(value);
    if (formatted === "n/a") {
      return "";
    }
    return `
      <div class="fabric-inspector-fact${tone ? ` tone-${classToken(tone)}` : ""}${wide ? " is-wide" : ""}">
        <span>${escapeHtml(label)}</span>
        <strong>${escapeHtml(formatted)}</strong>
      </div>
    `;
  }

  function selectedParams({
    systemId = state.selectedSystemId,
    enclosureId = state.selectedEnclosureId,
    force = null,
    includeMode = false,
  } = {}) {
    const params = new URLSearchParams();
    if (systemId) {
      params.set("system_id", systemId);
    }
    if (enclosureId) {
      params.set("enclosure_id", enclosureId);
    }
    if (force !== null) {
      params.set("force", force ? "true" : "false");
    }
    if (includeMode && state.mode !== "lanes") {
      params.set("mode", state.mode);
    }
    return params;
  }

  function appUrl(path, params = null) {
    const base = document.baseURI || window.location?.href || "http://localhost/";
    const url = new URL(String(path || "").replace(/^\/+/, ""), base);
    const query = params ? params.toString() : "";
    if (query) {
      url.search = url.search ? `${url.search}&${query}` : `?${query}`;
    }
    return `${url.pathname}${url.search}`;
  }

  function scopedUrl(path, options = {}) {
    return appUrl(path, selectedParams(options));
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
    if (state.offline) return;
    replaceLocationIfChanged(appUrl("sas-fabric", selectedParams({ includeMode: true })));
    const backHref = appUrl("./", selectedParams());
    elements.backLinks.forEach((link) => {
      link.href = backHref;
    });
  }

  async function fetchJson(url, options = {}) {
    const { readUiAuth = false, ...requestOptions } = options;
    const headers = { "Content-Type": "application/json", ...(requestOptions.headers || {}) };
    const requestHeaders = readUiAuth ? readUiAuthenticatedHeaders(url, headers) : headers;
    const response = await fetch(url, {
      ...requestOptions,
      headers: requestHeaders,
    });
    let payload;
    try {
      payload = await response.json();
    } catch (error) {
      if (!response.ok) {
        const failure = new Error(`Request failed with ${response.status}`);
        failure.status = response.status;
        failure.detail = null;
        throw failure;
      }
      throw error;
    }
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
    return payload;
  }

  const fabricCaches = new WeakMap();
  const snapshotSlotCaches = new WeakMap();

  function fabricCache(fabric) {
    if (!fabric || typeof fabric !== "object") {
      return null;
    }
    let cache = fabricCaches.get(fabric);
    if (!cache) {
      cache = {};
      fabricCaches.set(fabric, cache);
    }
    return cache;
  }

  function cachedFabricMap(fabric, name, build) {
    const cache = fabricCache(fabric);
    if (cache?.[name]) {
      return cache[name];
    }
    const built = build(fabric);
    if (cache) {
      cache[name] = built;
    }
    return built;
  }

  function nodeMap(fabric = state.fabric) {
    return cachedFabricMap(fabric, "nodeMap", (item) => new Map(list(item?.nodes).map((node) => [node.id, node])));
  }

  function linkMap(fabric = state.fabric) {
    return cachedFabricMap(fabric, "linkMap", (item) => new Map(list(item?.links).map((link) => [link.id, link])));
  }

  function traceMap(fabric = state.fabric) {
    return cachedFabricMap(fabric, "traceMap", (item) => new Map(list(item?.traces).map((trace) => [trace.id, trace])));
  }

  function aliasMap(fabric = state.fabric) {
    return cachedFabricMap(fabric, "aliasMap", (item) => new Map(list(item?.aliases).map((alias) => [alias.object_id, alias])));
  }

  function aliasForObject(objectId, fabric = state.fabric) {
    return objectId ? aliasMap(fabric).get(objectId) || null : null;
  }

  function displayLabel(item) {
    return item?.display_label || item?.alias || item?.label || item?.name || item?.id || "";
  }

  function rawLabel(item) {
    return item?.label || item?.name || item?.id || "";
  }

  function nodeById(nodeId, fabric = state.fabric) {
    return nodeId ? nodeMap(fabric).get(nodeId) || null : null;
  }

  function traceById(traceId, fabric = state.fabric) {
    return traceId ? traceMap(fabric).get(traceId) || null : null;
  }

  function diagnosticScore(diagnostics) {
    if (!diagnostics || typeof diagnostics !== "object") {
      return 0;
    }
    // Only normal messages: nothing to look at. Older payloads carry no warning count.
    if (diagnostics.warning_count === 0 && !Number(diagnostics.error_count || 0)) return 0;
    const severityWeight = {
      critical: 600,
      error: 420,
      warning: 180,
      info: 30,
    };
    const topFindingWeight = list(diagnostics.top_findings).reduce((total, finding) => (
      total + (severityWeight[classToken(finding.severity)] || 0) + (Number(finding.count || 0) * 10)
    ), 0);
    return topFindingWeight
      + (Number(diagnostics.error_count || 0) * 100)
      + (Number(diagnostics.ioc_terminated_count || 0) * 80)
      + (Number(diagnostics.sense_count || 0) * 55)
      + (Number(diagnostics.retry_count || 0) * 25)
      + Number(diagnostics.event_count || 0);
  }

  function kernelDiagnostics(item) {
    return item?.metrics?.kernel_diagnostics || null;
  }

  function bestDiagnosticNode(fabric = state.fabric) {
    return list(fabric?.nodes)
      .map((node) => ({ node, score: diagnosticScore(kernelDiagnostics(node)) }))
      .filter((entry) => entry.score > 0)
      .sort((left, right) => {
        if (right.score !== left.score) {
          return right.score - left.score;
        }
        return String(left.node.id || "").localeCompare(String(right.node.id || ""));
      })[0]?.node || null;
  }

  function devicesFromDiagnostics(diagnostics) {
    const devices = new Set(list(diagnostics?.devices));
    list(diagnostics?.top_findings).forEach((finding) => {
      list(finding?.affected?.devices).forEach((device) => devices.add(device));
    });
    list(diagnostics?.recent_events).forEach((event) => {
      if (event?.device) {
        devices.add(event.device);
      }
    });
    return devices;
  }

  function diagnosticDiskNames(diagnostics, fabric) {
    const names = list(diagnostics?.devices).map((device) => {
      const bay = list(fabric?.traces).find((trace) => trace.kind === "bay" && traceTouchesDevice(trace, new Set([device])));
      return bay ? `${diskLocation(sortedSlots(bay.slots)[0], bay).label} (${device})` : device;
    });
    const more = names.length > 12 ? `, +${names.length - 12}` : "";
    return `${names.slice(0, 12).join(", ") || "none named"}${more}`;
  }

  function traceTouchesDevice(trace, devices) {
    if (!trace || !devices?.size) {
      return false;
    }
    const metrics = trace.metrics || {};
    if (metrics.device_name && devices.has(metrics.device_name)) {
      return true;
    }
    return list(metrics.path_states).some((pathState) => devices.has(pathState.device_name))
      || list(metrics.mpr_devices).some((mprDevice) => devices.has(mprDevice.member_device_name));
  }

  function selectedTrace() {
    return traceById(state.selectedTraceId);
  }

  function selectedNode() {
    return nodeById(state.selectedNodeId);
  }

  function currentSelectionRef() {
    if (state.selectedTraceId) {
      return { kind: "trace", id: state.selectedTraceId };
    }
    if (state.selectedNodeId) {
      return { kind: "node", id: state.selectedNodeId };
    }
    return null;
  }

  function selectionRefEquals(left, right) {
    return Boolean(left && right && left.kind === right.kind && left.id === right.id);
  }

  function selectionRefKey(ref) {
    return ref ? `${ref.kind}:${ref.id}` : "";
  }

  function selectionRefExists(ref, fabric = state.fabric) {
    if (!ref) {
      return false;
    }
    if (ref.kind === "trace") {
      return Boolean(traceById(ref.id, fabric));
    }
    if (ref.kind === "node") {
      return Boolean(nodeById(ref.id, fabric));
    }
    return false;
  }

  function selectionRefLabel(ref, fabric = state.fabric) {
    if (!ref) {
      return "";
    }
    if (ref.kind === "trace") {
      const trace = traceById(ref.id, fabric);
      return trace ? `Trace: ${displayLabel(trace) || trace.id}` : ref.id;
    }
    const node = nodeById(ref.id, fabric);
    return node ? `${formatKind(node.kind)}: ${displayLabel(node) || node.id}` : ref.id;
  }

  function pruneSelectionTrail(fabric = state.fabric) {
    const current = currentSelectionRef();
    const seen = new Set();
    state.selectionTrail = state.selectionTrail.filter((ref) => {
      if (!selectionRefExists(ref, fabric) || selectionRefEquals(ref, current)) {
        return false;
      }
      const key = selectionRefKey(ref);
      if (seen.has(key)) {
        return false;
      }
      seen.add(key);
      return true;
    });
  }

  function pushCurrentSelectionToTrail() {
    const current = currentSelectionRef();
    if (!current || !selectionRefExists(current)) {
      return;
    }
    const last = state.selectionTrail[state.selectionTrail.length - 1];
    if (selectionRefEquals(current, last)) {
      return;
    }
    state.selectionTrail = state.selectionTrail.filter((ref) => !selectionRefEquals(ref, current));
    state.selectionTrail.push(current);
    if (state.selectionTrail.length > 6) {
      state.selectionTrail = state.selectionTrail.slice(state.selectionTrail.length - 6);
    }
  }

  function setSelectionRef(ref, { pushTrail = true } = {}) {
    if (!ref || !selectionRefExists(ref)) {
      return false;
    }
    if (selectionRefEquals(ref, currentSelectionRef())) {
      return true;
    }
    closeAliasEditor();
    const trailIndex = state.selectionTrail.findIndex((trailRef) => selectionRefEquals(trailRef, ref));
    if (trailIndex >= 0) {
      state.selectionTrail = state.selectionTrail.slice(0, trailIndex);
    } else if (pushTrail) {
      pushCurrentSelectionToTrail();
    }
    return setSelectionDirect(ref);
  }

  function defaultTraceId(fabric = state.fabric) {
    const traces = list(fabric?.traces);
    if (!traces.length) {
      return null;
    }
    const degradedPath = traces.find((trace) => {
      if (trace.kind !== "path") {
        return false;
      }
      const status = classToken(trace.metrics?.state || trace.status || trace.label);
      return !["active", "online", "passive", "standby"].includes(status);
    });
    if (degradedPath) {
      return degradedPath.id;
    }
    return (traces.find((trace) => trace.kind === "path") || traces[0]).id;
  }

  function resolveTraceId(traceId, fabric = state.fabric) {
    if (traceId && traceById(traceId, fabric)) {
      return traceId;
    }
    return defaultTraceId(fabric);
  }

  function rememberDiskTrace(traceId, fabric = state.fabric) {
    const trace = traceById(traceId, fabric);
    if (trace?.kind === "bay" && sortedSlots(trace.slots).length) {
      state.selectedDiskTraceId = trace.id;
      return trace;
    }
    return null;
  }

  function rememberedDiskTrace(fabric = state.fabric) {
    const trace = rememberDiskTrace(state.selectedDiskTraceId, fabric);
    if (!trace) {
      state.selectedDiskTraceId = null;
    }
    return trace;
  }

  function defaultDiskTraceId(fabric = state.fabric) {
    const traces = list(fabric?.traces);
    const tracesById = traceMap(fabric);
    const diagnosticNode = bestDiagnosticNode(fabric);
    const diagnosticDevices = devicesFromDiagnostics(kernelDiagnostics(diagnosticNode));
    const deviceTrace = traces.find((trace) => trace.kind === "bay" && traceTouchesDevice(trace, diagnosticDevices));
    if (deviceTrace) {
      return deviceTrace.id;
    }
    const degradedTrace = traceById(defaultTraceId(fabric), fabric);
    for (const slotNumber of sortedSlots(degradedTrace?.slots)) {
      const bayTrace = tracesById.get(`bay:${slotNumber}`);
      if (bayTrace && diskTraceHasDisk(bayTrace)) {
        return bayTrace.id;
      }
    }
    return traces.find((trace) => trace.kind === "bay" && diskTraceHasDisk(trace))?.id
      || traces.find((trace) => trace.kind === "bay")?.id
      || defaultTraceId(fabric);
  }

  function defaultSelectionRef(fabric = state.fabric, mode = state.mode) {
    if (mode === "topology") {
      // Topology selects only what is pinned in its drawing.
      return null;
    }
    if (mode === "disk") {
      const diskTraceId = defaultDiskTraceId(fabric);
      return diskTraceId ? { kind: "trace", id: diskTraceId } : null;
    }
    if (mode === "impact") {
      const traceId = defaultTraceId(fabric);
      return traceId ? { kind: "trace", id: traceId } : null;
    }
    const diagnosticNode = bestDiagnosticNode(fabric);
    if (diagnosticNode) {
      return { kind: "node", id: diagnosticNode.id };
    }
    const traceId = defaultTraceId(fabric);
    return traceId ? { kind: "trace", id: traceId } : null;
  }

  function setSelectionDirect(ref) {
    if (!ref || !selectionRefExists(ref)) {
      state.selectedTraceId = null;
      state.selectedNodeId = null;
      return false;
    }
    if (ref.kind === "trace") {
      state.selectedTraceId = ref.id;
      state.selectedNodeId = null;
      rememberDiskTrace(ref.id);
      return true;
    }
    if (ref.kind === "node") {
      state.selectedNodeId = ref.id;
      state.selectedTraceId = null;
      return true;
    }
    return false;
  }

  function ensureSelectionForMode(fabric = state.fabric, { force = false, mode = state.mode } = {}) {
    const current = currentSelectionRef();
    if (!force && current && selectionRefExists(current, fabric)) {
      return;
    }
    setSelectionDirect(defaultSelectionRef(fabric, mode));
  }

  function selectedSlots() {
    const trace = selectedTrace();
    if (trace) {
      return new Set(sortedSlots(trace.slots));
    }
    const node = selectedNode();
    if (node) {
      return new Set(sortedSlots(node.related_slots));
    }
    return new Set();
  }

  function slotsOverlap(left, rightSet) {
    return sortedSlots(left).some((slot) => rightSet.has(slot));
  }

  function selectionTouchesNode(nodeId) {
    const trace = selectedTrace();
    if (trace && list(trace.node_ids).includes(nodeId)) {
      return true;
    }
    const node = selectedNode();
    return Boolean(node && node.id === nodeId);
  }

  function selectionTouchesSlots(slots) {
    const slotSet = selectedSlots();
    return slotSet.size > 0 && slotsOverlap(slots, slotSet);
  }

  function sesNodeTouchesSlot(node, slotNumber) {
    return node?.kind === "ses-enclosure" && sortedSlots(node.related_slots).includes(Number(slotNumber));
  }

  function slotByNumber(slotNumber) {
    const snapshot = state.snapshot;
    if (!snapshot || typeof snapshot !== "object") {
      return null;
    }
    let slotsByNumber = snapshotSlotCaches.get(snapshot);
    if (!slotsByNumber) {
      slotsByNumber = new Map();
      list(snapshot.slots).forEach((slot) => {
        const key = Number(slot?.slot);
        if (Number.isFinite(key) && !slotsByNumber.has(key)) {
          slotsByNumber.set(key, slot);
        }
      });
      snapshotSlotCaches.set(snapshot, slotsByNumber);
    }
    return slotsByNumber.get(Number(slotNumber)) || null;
  }

  // The bay kind/ID is a compatibility key, not physical-location evidence.
  function diskLocation(slotNumber, trace = traceById(`bay:${slotNumber}`, state.fabric)) {
    const slot = slotByNumber(slotNumber);
    const provenance = [trace?.metrics, slot, slot?.raw_status].filter(Boolean);
    const denied = provenance.some((item) => item.physical_location_known === false || item.virtual_enclosure === true);
    const physical = !denied && provenance.some((item) => item.physical_location_known === true);
    const kind = physical ? "Bay" : "Disk";
    const number = Number.isInteger(slotNumber) ? (physical ? formatSlotLabel(slotNumber) : String(slotNumber + 1)) : "";
    return { physical, kind, label: `${kind} ${number}`.trim() };
  }

  function smartCacheKey(slotNumber) {
    if (!fabricScopeIsCurrent(false)) return null;
    const slot = slotByNumber(slotNumber);
    if (!slot || slot.identity_state === "unknown" || slotOccupancy(slot) !== "present") return null;
    const identity = [slot.serial, slot.logical_unit_id, slot.gptid].map((value) => String(value || "").trim());
    if (!identity.some(Boolean)) return null;
    return JSON.stringify([state.snapshot.selected_system_id, state.snapshot.selected_enclosure_id || null, slot.enclosure_id, slotNumber, slot.device_name, identity]);
  }

  function pruneSmartCache() {
    const slots = list(state.snapshot?.slots);
    const keys = new Set(slots.map((slot) => smartCacheKey(slot.slot)).filter(Boolean));
    const keepBays = new Set(slots
      .filter((slot) => slotOccupancy(slot) === "unknown" || (slotOccupancy(slot) === "present" && !smartCacheKey(slot.slot)))
      .map((slot) => JSON.stringify([state.snapshot?.selected_system_id, state.snapshot?.selected_enclosure_id || null, slot.enclosure_id, slot.slot])));
    for (const key of new Set([...Object.keys(state.smartSummaries), ...Object.keys(state.smartRequests)])) {
      if (keys.has(key)) continue;
      delete state.smartRequests[key];
      let keep = false;
      if (keepBays.size && uiShared.isSmartEntryFailed(state.smartSummaries[key])) {
        try { const parsed = JSON.parse(key); keep = Array.isArray(parsed) && keepBays.has(JSON.stringify(parsed.slice(0, 4))); } catch {}
      }
      if (!keep) delete state.smartSummaries[key];
    }
  }

  function smartSummaryEntryForSlot(slotNumber) {
    if (!Number.isInteger(Number(slotNumber))) return null;
    if (state.offline) {
      const data = bootstrap.smartSummaries?.[slotNumber] || null;
      return data ? { loading: false, refreshing: false, data } : null;
    }
    const key = smartCacheKey(slotNumber);
    return key ? state.smartSummaries[key] || null : null;
  }

  function smartSummaryForSlot(slotNumber) {
    const entry = smartSummaryEntryForSlot(slotNumber);
    return entry && "data" in entry ? entry.data : entry;
  }

  function selectedSmartSlotNumber() {
    const trace = selectedDiskTrace(state.fabric);
    const slotNumber = sortedSlots(trace?.slots)[0];
    return Number.isInteger(slotNumber) ? slotNumber : null;
  }

  function formatInteger(value) {
    // Number(null), Number(false) and Number("") are 0: an absent value is not a zero reading.
    if (value === null || value === undefined || value === "" || typeof value === "boolean") {
      return "";
    }
    const numberValue = Number(value);
    return Number.isFinite(numberValue) ? numberValue.toLocaleString() : "";
  }

  function formatSmartBytes(value) {
    const numberValue = Number(value);
    if (!Number.isFinite(numberValue) || numberValue <= 0) {
      return "";
    }
    const units = ["B", "KB", "MB", "GB", "TB", "PB"];
    let scaled = numberValue;
    let unitIndex = 0;
    while (scaled >= 1000 && unitIndex < units.length - 1) {
      scaled /= 1000;
      unitIndex += 1;
    }
    return `${scaled >= 10 ? scaled.toFixed(1) : scaled.toFixed(2)} ${units[unitIndex]}`;
  }

  function formatSmartPowerOn(summary) {
    if (!summary) {
      return "";
    }
    // An absent power-on time (null) is omitted like any other absent SMART
    // field; smartPowerOnNotRead says when it was reported but not read.
    const isCount = value => Number.isInteger(value) && value >= 0;
    if (isCount(summary.power_on_days)) {
      return `${formatInteger(summary.power_on_days)} d`;
    }
    if (isCount(summary.power_on_hours)) {
      return `${formatInteger(summary.power_on_hours)} h`;
    }
    return "";
  }

  // The SMART JSON reported a power-on time but in a form that could not be
  // read: say so instead of omitting it like an absent one.
  function smartPowerOnNotRead(summary) {
    const unread = Array.isArray(summary?.unread_fields) ? summary.unread_fields : [];
    return !formatSmartPowerOn(summary) && (unread.includes("power_on_hours") || unread.includes("power_on_days"));
  }

  function formatSmartPowerOnFact(summary) {
    return formatSmartPowerOn(summary) || (smartPowerOnNotRead(summary) ? "not read" : "");
  }

  // A field listed in unread_fields was reported but could not be read: it is
  // shown as not read, and the slot does not fill it (the summary API already
  // took any inventory reading of that field).
  function smartFieldNotRead(summary, ...fields) {
    const unread = Array.isArray(summary?.unread_fields) ? summary.unread_fields : [];
    return fields.some((field) => unread.includes(field));
  }

  // The disk Health fact: confirmed fault, else SMART health and temperature, else the inventory's.
  function smartHealthFact(summary, slot, smartEntry = null, faultText = null) {
    return uiShared.formatSmartHealthFact(summary, slot, slotOccupancy(slot), smartEntry, faultText);
  }

  function smartSummaryLine(summary, entry = null) {
    return uiShared.formatSmartSummaryLine(summary, entry, {
      formatPowerOn: formatSmartPowerOn, powerOnNotRead: smartPowerOnNotRead, formatTime: formatTimestamp,
    });
  }

  function renderSmartSummaryCard(slotNumber, slot) {
    const summary = smartSummaryForSlot(slotNumber);
    const key = smartCacheKey(slotNumber);
    const entry = key ? state.smartSummaries?.[key] || null : null;
    const smartFact = uiShared.effectiveSmartHealth(slot, entry);
    const loading = Boolean(entry?.loading || (key && state.smartRequests[key]));
    const canRetry = Boolean(entry?.timedOut && !entry.loading && !entry.refreshing && !state.offline);
    const retryBtn = canRetry ? ' <button type="button" class="button secondary small" id="fabric-smart-retry-button">Retry SMART</button>' : "";
    const retryNote = (entry?.loading || entry?.refreshing) && entry.retryNote ? `<p class="fabric-empty-note">${escapeHtml(entry.retryNote)}</p>` : "";
    if (!summary && loading) return `<div class="fabric-identity-card"><span>${escapeHtml(entry?.retryNote || "Loading selected-disk SMART...")}</span></div>`;
    if (!summary && smartFact) {
      const factHealth = uiShared.formatSmartHealthText({ smart_health_status: smartFact.result === "failed" ? "FAILED" : (smartFact.words || "PASSED"), smart_health_words: smartFact.words });
      const factTime = smartFact.readAt ? formatTimestamp(new Date(smartFact.readAt).toISOString()) : "";
      return `<div class="fabric-identity-card fabric-smart-card"><div>${factHealth ? `<span><em>Health</em>${escapeHtml(factHealth)}</span>` : ""}${factTime ? `<span><em>Read</em>${escapeHtml(factTime)}</span>` : ""}</div></div>`;
    }
    if (!summary) return `<div class="fabric-identity-card"><span class="fabric-empty-note">${!key && slotOccupancy(slot) === "present" ? "SMART is not shown while this disk has no serial or other persistent ID." : "SMART detail has not loaded yet."}</span></div>`;
    if (summary.available === false) return `<div class="fabric-identity-card"><span class="fabric-empty-note">${escapeHtml(summary.message || "SMART detail is unavailable for this disk.")}${retryBtn}</span></div>`;
    const keptText = uiShared.smartKeptReadingNote(entry, formatTimestamp);
    const keptNote = keptText ? `<p class="fabric-empty-note">${escapeHtml(keptText)}${retryBtn}</p>` : "";
    const notRead = (field, text = "not read") => (smartFieldNotRead(summary, field) ? text : null);
    const lastTest = notRead("last_test_type") || notRead("last_test_status") || [summary.last_test_type, summary.last_test_status].filter(Boolean).join(" / ");
    const ioTotals = [formatSmartBytes(summary.bytes_read) ? `R ${formatSmartBytes(summary.bytes_read)}` : notRead("bytes_read", "R not read"), formatSmartBytes(summary.bytes_written) ? `W ${formatSmartBytes(summary.bytes_written)}` : notRead("bytes_written", "W not read")].filter(Boolean).join(" / ");
    const errorCounts = [summary.media_errors != null ? `media ${formatInteger(summary.media_errors)}` : notRead("media_errors", "media not read"), summary.non_medium_errors != null ? `non-medium ${formatInteger(summary.non_medium_errors)}` : null, summary.interface_crc_errors != null ? `CRC ${formatInteger(summary.interface_crc_errors)}` : notRead("interface_crc_errors", "CRC not read")].filter(Boolean).join(" / ");
    const transport = [summary.transport_protocol || notRead("transport_protocol") || slot?.transport_protocol, summary.negotiated_link_rate || notRead("negotiated_link_rate", "link rate not read"), summary.sas_address || notRead("sas_address", "SAS address not read") || slot?.sas_address].filter(Boolean).join(" / ");
    const health = uiShared.formatSmartHealthText(summary) || notRead("smart_health_status");
    const readStamp = !keptNote && (smartFact?.readAt || entry?.readAt) ? formatTimestamp(new Date(smartFact?.readAt || entry.readAt).toISOString()) : "";
    const temperature = summary.temperature_c != null ? `${summary.temperature_c} C` : notRead("temperature_c");
    const firmware = summary.firmware_version || notRead("firmware_version");
    const facts = [
      ["Health", health], ["Read", readStamp], ["Temp", temperature], ["Power on", formatSmartPowerOnFact(summary)],
      ["Last test", lastTest], ["I/O totals", ioTotals], ["Errors", errorCounts], ["Transport", transport], ["Firmware", firmware],
    ].filter(([, value]) => value).map(([label, value]) => `<span><em>${label}</em>${escapeHtml(value)}</span>`).join("");
    return `<div class="fabric-identity-card fabric-smart-card">${retryNote || keptNote}<div>${facts}</div></div>`;
  }

  function ensureSelectedSmartSummary() {
    if (state.offline || !fabricScopeIsCurrent()) return;
    const slotNumber = selectedSmartSlotNumber();
    if (!Number.isInteger(slotNumber) || state.fabric.available === false) return;
    const slot = slotByNumber(slotNumber);
    if (!slot || (!slot.device_name && !list(slot.smart_device_names).length && !slot.serial)) return;
    const key = smartCacheKey(slotNumber);
    const previous = key ? state.smartSummaries[key] : null;
    const needsRead = uiShared.smartSummaryEntryNeedsRead(previous, 300000);
    if (!key || state.smartRequests[key] || !needsRead) return;
    const owner = uiShared.startSmartSummaryRead(previous);
    state.smartSummaries[key] = owner;
    state.smartRequests[key] = owner;
    const stillCurrent = () => state.smartRequests[key] === owner && state.smartSummaries[key] === owner && smartCacheKey(slotNumber) === key;
    const readSmart = () => fetchJson(scopedUrl(`/api/slots/${slotNumber}/smart`), { signal: AbortSignal.timeout(SMART_SUMMARY_REQUEST_TIMEOUT_MS) });
    const wait = (delayMs) => new Promise((resolve) => window.setTimeout(resolve, delayMs));
    const request = uiShared.retryBusyRead(readSmart, {
      isCurrent: stillCurrent,
      onRetry: (attempt, delayMs) => {
        owner.retryNote = uiShared.busyReadRetryMessage(attempt, delayMs);
        if (!state.aliasEditObjectId && smartCacheKey(selectedSmartSlotNumber()) === key) render();
      },
      wait,
    });
    request
      .then((summary) => {
        if (!stillCurrent()) return;
        state.smartSummaries[key] = uiShared.settleSmartSummaryEntry(owner, summary, null, { timeoutMs: SMART_SUMMARY_REQUEST_TIMEOUT_MS });
      })
      .catch((error) => {
        if (!stillCurrent()) return;
        state.smartSummaries[key] = uiShared.settleSmartSummaryEntry(owner, null, error, { timeoutMs: SMART_SUMMARY_REQUEST_TIMEOUT_MS });
      })
      .finally(() => {
        const accepted = state.smartRequests[key] === owner && smartCacheKey(slotNumber) === key;
        if (state.smartRequests[key] === owner) delete state.smartRequests[key];
        if (accepted && !state.aliasEditObjectId && smartCacheKey(selectedSmartSlotNumber()) === key) render();
      });
  }

  function affectedSlotSummary(slots) {
    const slotRecords = sortedSlots(slots).map(slotByNumber).filter(Boolean);
    const pools = Array.from(new Set(slotRecords.map((slot) => slot.pool_name).filter(Boolean))).sort();
    const vdevs = Array.from(new Set(slotRecords.map((slot) => slot.vdev_name).filter(Boolean))).sort();
    const devices = Array.from(new Set(slotRecords.map((slot) => slot.device_name).filter(Boolean))).sort();
    return { pools, vdevs, devices };
  }

  function relatedTracesForNode(node, fabric = state.fabric) {
    if (!node) {
      return [];
    }
    return list(fabric?.traces).filter((traceItem) => (
      list(traceItem.node_ids).includes(node.id)
    )).sort(compareFabricTraceFlow);
  }

  function traceIsInSelectionTrail(traceId) {
    return state.selectionTrail.some((ref) => ref.kind === "trace" && ref.id === traceId);
  }

  function renderNodeButton(node, { label = null, meta = null, extra = "" } = {}) {
    if (!node) {
      return "";
    }
    const selected = state.selectedNodeId === node.id;
    const related = selectionTouchesNode(node.id) || selectionTouchesSlots(node.related_slots);
    return `
      <button type="button" class="fabric-node-card status-${classToken(node.status)}${selected ? " is-selected" : ""}${related ? " is-related" : ""} ${extra}" data-fabric-node="${escapeHtml(node.id)}">
        <span class="fabric-node-kind">${escapeHtml(node.kind === "bay" ? diskLocation(sortedSlots(node.related_slots)[0], node).kind : formatKind(node.kind))}</span>
        <strong>${escapeHtml(label || displayLabel(node) || node.id)}</strong>
        <span>${escapeHtml(meta || nodeMeta(node))}</span>
      </button>
    `;
  }

  function nodeMeta(node, fallback = {}) {
    const metrics = node?.metrics || {};
    return [
      fallback.pcie_slot || metrics.pcie_slot || node?.raw?.pcie_slot,
      fallback.board || metrics.board,
      metrics.temperature ? `temp ${metrics.temperature}` : null,
      metrics.firmware ? `fw ${metrics.firmware}` : null,
      metrics.linked_phys ? `${metrics.linked_phys}/${metrics.num_phys || "?"} phys` : null,
      sortedSlots(node?.related_slots).length ? `${sortedSlots(node.related_slots).length} ${sortedSlots(node.related_slots).every((slotNumber) => diskLocation(slotNumber, node.kind === "bay" ? node : undefined).physical) ? "bay" : "disk"}${sortedSlots(node.related_slots).length === 1 ? "" : "s"}` : null,
      node?.raw_id,
    ].filter(Boolean).join(" / ") || "n/a";
  }

  // A count without complete, affirmative member evidence is not a location.
  function aggregateDiskNoun(slots, count = slots.length) {
    return slots.length > 0 && Number(count) === slots.length
      && slots.every((slotNumber) => diskLocation(slotNumber).physical) ? "bay" : "disk";
  }

  // A count is a measurement only when its read was whole. The producer says
  // which controller-side counts were not read (CORE `raw.controller_read`).
  // complete | partial | not_read, or unknown when a CORE payload does not
  // say (same rule as the Topology status chips). Payloads outside the CORE
  // controller-read contract never carry the field and keep their counts.
  function fabricCountState(fabric, domain) {
    const counts = fabric?.raw?.controller_read?.counts;
    const core = fabric?.platform === "core" || fabric?.raw?.fabric_kind === "core_mpr";
    if (!counts || typeof counts !== "object") return core ? "unknown" : "complete";
    const value = counts[domain];
    if (value === undefined || value === null) return "unknown";
    return value === "complete" || value === "partial" ? value : "not_read";
  }

  // A count the producer marks partial or not read: "not read" wording.
  function fabricCountsIncomplete(fabric) {
    return ["controllers", "paths", "expanders", "enclosures"].some((domain) => !["complete", "unknown"].includes(fabricCountState(fabric, domain)))
      || Number(fabric?.raw?.controller_read?.unread_phy_tables) > 0;
  }

  // Any count not reported complete, including one whose completeness was
  // not reported. Keeps the page off OK and keeps unclaimed inventory bays
  // drawn: a known bay never disappears because nobody vouched for a count.
  function fabricCountsUnvouched(fabric) {
    return fabricCountsIncomplete(fabric)
      || ["controllers", "paths", "expanders", "enclosures"].some((domain) => fabricCountState(fabric, domain) === "unknown");
  }

  // "3", "at least 3" (some reads missing), "not read", or for a count whose
  // completeness was not reported "3, completeness not reported" or "not
  // reported". Never a bare number for a count nobody vouched for.
  function fabricCountText(fabric, domain, count) {
    const readState = fabricCountState(fabric, domain);
    if (readState === "complete") return String(count);
    if (readState === "unknown") return count > 0 ? `${count}, completeness not reported` : "not reported";
    return readState === "partial" && count > 0 ? `at least ${count}` : "not read";
  }

  function fabricCountPhrase(fabric, domain, count, noun) {
    const readState = fabricCountState(fabric, domain);
    const plural = `${noun}s`;
    if (readState === "complete") return `${count} ${count === 1 ? noun : plural}`;
    if (readState === "unknown") return count > 0 ? `${count} ${count === 1 ? noun : plural}, completeness not reported` : `${plural} not reported`;
    return readState === "partial" && count > 0 ? `at least ${count} ${count === 1 ? noun : plural}` : `${plural} not read`;
  }

  // The Storage Fabric page's reader of a row's occupancy: "present", "empty"
  // or "unknown" (`presence_known: false` means nobody read the bay). Same
  // rule as slotOccupancy in app.js.
  function slotOccupancy(slot) {
    if (!slot || slot.presence_known === false) return "unknown";
    const flag = typeof slot.present === "boolean" ? slot.present : slot.occupied;
    if (typeof flag !== "boolean") return "unknown";
    return flag ? "present" : "empty";
  }

  // A disk is in a row only when the inventory says one is present; unknown
  // or empty occupancy is not a disk.
  function slotHoldsDisk(slotNumber) {
    return slotOccupancy(slotByNumber(slotNumber)) === "present";
  }

  // Inventory rows: bays when every row has a physical location (a bay is a
  // bay whatever it holds), disks when every row holds a confirmed disk,
  // otherwise entries.
  function inventoryRowNoun(slots) {
    if (aggregateDiskNoun(slots) === "bay") return "bays";
    return slots.every(slotHoldsDisk) ? "disks" : "entries";
  }

  function hostDiskSummary(fabric) {
    const slots = sortedSlots(list(fabric.traces).filter((trace) => trace.kind === "bay").flatMap((trace) => list(trace.slots)));
    const noun = inventoryRowNoun(slots);
    const plural = slots.length === 1 ? "" : "s";
    if (noun !== "entries") return `${slots.length} ${noun.slice(0, -1)}${plural}`;
    const disks = slots.filter(slotHoldsDisk).length;
    return `${slots.length} inventory ${slots.length === 1 ? "entry" : "entries"}, ${disks} confirmed disk${disks === 1 ? "" : "s"}`;
  }

  function renderPathButton(path, { compact = false, fabric = state.fabric } = {}) {
    const trace = traceById(path.id);
    const selected = state.selectedTraceId === path.id;
    const slots = sortedSlots(path.slots || trace?.slots);
    const related = selected || selectionTouchesSlots(slots);
    const stateName = path.state || trace?.metrics?.state || "unknown";
    const slotListOptions = { limit: compact ? 16 : 28, expandKey: `path:${path.id}` };
    const portFacts = list(path.sas_transport_port_ids).map((id) => window.SasFabricTransport?.resolveTransportPort?.(fabric, id));
    const phyNote = portFacts.map((port) => port?.state === "read" ? `${port.phys.length} reported PHY rows` : "PHY rows not read").join(" / ") || (fabric.raw?.sas_transport_available === true ? "PHY rows not read" : "");
    return `
      <div class="fabric-path-cell" data-fabric-slot-cell="${escapeHtml(slotListOptions.expandKey)}" data-fabric-slot-limit="${slotListOptions.limit}">
        <button type="button" class="fabric-path-card status-${classToken(stateName)}${selected ? " is-selected" : ""}${related ? " is-related" : ""}${compact ? " compact" : ""}" data-fabric-trace="${escapeHtml(path.id)}"${phyNote ? ` title="${escapeHtml(phyNote)}"` : ""}>
          <span>${escapeHtml(path.controller_label || path.controller || "path")}</span>
          <strong>${escapeHtml(displayLabel(path) || stateName)}</strong>
          <small>${escapeHtml(`${path.count || slots.length || 0} ${aggregateDiskNoun(slots, path.count || slots.length)}${(path.count || slots.length) === 1 ? "" : "s"}`)}</small>
          <em>${renderSlotList(slots, slotListOptions)}</em>
        </button>
        ${renderSlotOverflowToggle(slots, slotListOptions)}
      </div>
    `;
  }

  function renderNodeGrid(nodes, limit = 12, emptyText = "No objects reported") {
    const visible = list(nodes).slice(0, limit);
    if (!visible.length) {
      return `<span class="fabric-empty-note">${escapeHtml(emptyText)}</span>`;
    }
    const overflow = nodes.length > limit ? `<span class="fabric-empty-note">+${nodes.length - limit} more</span>` : "";
    return `${visible.map((node) => renderNodeButton(node, { extra: "compact" })).join("")}${overflow}`;
  }

  // `rowNoun` (bays, disks or entries) names the overflow of an inventory
  // group; other callers keep the location-aware bay/disk noun.
  function renderBayChips(slots, limit = 96, { modeTarget = "", rowNoun = null } = {}) {
    const sorted = sortedSlots(slots);
    if (!sorted.length) {
      return '<span class="fabric-empty-note">No mapped disks</span>';
    }
    const activeSlots = selectedSlots();
    const chips = sorted.slice(0, limit).map((slotNumber) => {
      const selected = activeSlots.has(slotNumber);
      const slot = slotByNumber(slotNumber);
      const title = [slot?.device_name, slot?.pool_name, slot?.vdev_name].filter(Boolean).join(" / ");
      const modeTargetAttribute = modeIds.has(modeTarget)
        ? ` data-fabric-mode-target="${escapeHtml(modeTarget)}"`
        : "";
      return `
        <button type="button" class="fabric-bay-chip${selected ? " is-selected" : ""}" data-fabric-trace="bay:${slotNumber}"${modeTargetAttribute} title="${escapeHtml(title || diskLocation(slotNumber).label)}">
          ${escapeHtml(formatSlotLabel(slotNumber))}
        </button>
      `;
    }).join("");
    const hidden = sorted.length - limit;
    const hiddenNoun = !rowNoun ? `${aggregateDiskNoun(sorted)}s`
      : hidden !== 1 ? rowNoun : rowNoun === "entries" ? "entry" : rowNoun.slice(0, -1);
    const overflow = hidden > 0 ? `<span class="fabric-empty-note">+${hidden} ${hiddenNoun}</span>` : "";
    return `${chips}${overflow}`;
  }

  // An empty lane list is "No objects reported" only when that list was read.
  function laneListEmptyText(fabric, controllerName, listName) {
    const read = fabric?.raw?.controller_read;
    if (!read) return "No objects reported";
    const state = read.lists?.[controllerName]?.[listName];
    return state === "read" || state === "empty" ? "No objects reported" : "Not read";
  }

  function renderLanesMode(fabric) {
    const copy = fabricViewCopy(fabric);
    const nodes = nodeMap(fabric);
    const hostNode = nodes.get("host") || {
      id: "host",
      kind: "host",
      label: fabric.system_label || fabric.system_id || "Host",
      metrics: {},
    };
    const controllerRecords = list(fabric.controllers).length
      ? list(fabric.controllers)
      : list(fabric.nodes).filter((node) => node.kind === "controller").map((node) => ({
        id: node.id,
        name: node.label,
        display_label: displayLabel(node),
        alias: node.alias,
        related_slots: node.related_slots,
      }));
    const claimedSlots = new Set();
    const lanes = controllerRecords.map((controller) => {
      const controllerId = controller.id || `controller:${controller.name}`;
      const controllerNode = nodes.get(controllerId);
      const controllerName = controller.name || controllerNode?.label || controllerId.replace(/^controller:/, "");
      const paths = list(fabric.paths).filter((path) => path.controller === controllerName);
      const expanders = sortFabricNodesForLane(list(fabric.nodes).filter((node) => node.kind === "expander" && node.controller_id === controllerId));
      const enclosures = sortFabricNodesForLane(list(fabric.nodes).filter((node) => (
        ["mpr-enclosure", "ses-enclosure", "storage-enclosure"].includes(node.kind) && (node.controller_id === controllerId || (fabric?.raw?.sas_transport_available === true && list(node.raw?.controller_ids).includes(controllerId)))
      )));
      const laneSlots = new Set(sortedSlots(controller.related_slots || controllerNode?.related_slots));
      paths.forEach((path) => sortedSlots(path.slots).forEach((slot) => laneSlots.add(slot)));
      expanders.forEach((node) => sortedSlots(node.related_slots).forEach((slot) => laneSlots.add(slot)));
      enclosures.forEach((node) => sortedSlots(node.related_slots).forEach((slot) => laneSlots.add(slot)));
      const slots = Array.from(laneSlots).sort((left, right) => left - right);
      slots.forEach((slot) => claimedSlots.add(slot));
      const related = selectionTouchesNode(controllerId) || selectionTouchesSlots(slots);
      return `
        <section class="fabric-dedicated-lane${related ? " is-related" : ""}">
          <div class="fabric-stage controller">
            <span class="fabric-stage-title">${escapeHtml(copy.laneStages.controller)}</span>
            ${renderNodeButton(controllerNode || { id: controllerId, kind: "controller", label: controllerName, related_slots: slots, status: "unknown", metrics: {} }, {
              label: controller.display_label || controller.alias || displayLabel(controllerNode) || controllerName,
              meta: nodeMeta(controllerNode, controller) || controller.device || copy.laneStages.controller,
            })}
          </div>
          <div class="fabric-stage">
            <span class="fabric-stage-title">${escapeHtml(copy.laneStages.paths)}</span>
            <div class="fabric-path-grid">${paths.length ? paths.map((path) => renderPathButton(path, { compact: true, fabric })).join("") : '<span class="fabric-empty-note">No path states reported</span>'}</div>
          </div>
          <div class="fabric-stage">
            <span class="fabric-stage-title">${escapeHtml(copy.laneStages.expanders)}</span>
            <div class="fabric-node-grid">${renderNodeGrid(expanders, 8, laneListEmptyText(fabric, controllerName, "expanders"))}</div>
          </div>
          <div class="fabric-stage">
            <span class="fabric-stage-title">${escapeHtml(copy.laneStages.enclosures)}</span>
            <div class="fabric-node-grid">${renderNodeGrid(enclosures, 8, laneListEmptyText(fabric, controllerName, "enclosures"))}</div>
          </div>
          <div class="fabric-stage">
            <span class="fabric-stage-title">${escapeHtml(aggregateDiskNoun(slots) === "bay" ? copy.laneStages.bays : copy.laneStages.bays.replace("Bays", "Disks"))}</span>
            <div class="fabric-bay-grid">${renderBayChips(slots, 120)}</div>
          </div>
        </section>
      `;
    }).join("");
    return `
      <div class="fabric-host-strip">
        ${renderNodeButton(hostNode, {
          label: displayLabel(hostNode) || "Host",
          meta: `${fabricCountPhrase(fabric, "controllers", controllerRecords.length, copy.hostControllerNoun)} / ${fabricCountPhrase(fabric, "paths", list(fabric.paths).length, "path")} / ${hostDiskSummary(fabric)}`,
          extra: "host",
        })}
      </div>
      <div class="fabric-lane-board">${lanes ? `${lanes}${renderUnattachedInventory(fabric, copy, claimedSlots)}` : renderLanesWithoutController(fabric, copy)}</div>
    `;
  }

  function inventoryBaySlots(fabric) {
    return sortedSlots(list(fabric.nodes)
      .filter((node) => node.kind === "bay")
      .flatMap((node) => list(node.related_slots)));
  }

  // CORE without readable controller output still knows its bays: draw them
  // instead of an empty board; the status and warning list say why.
  function renderLanesWithoutController(fabric, copy) {
    const slots = inventoryBaySlots(fabric);
    if (fabric.platform !== "core" || !slots.length) {
      return '<div class="warning-item muted compact">No controller lanes are available yet.</div>';
    }
    return renderInventoryBayGroup(copy, slots, (noun) => `Controller data could not be read. The ${noun} below come from the inventory.`);
  }

  // On a CORE read not reported whole (partial, not read, or completeness
  // not reported), bays no controller lane claims are still drawn, without
  // guessing which controller or path they hang off.
  function renderUnattachedInventory(fabric, copy, claimedSlots) {
    if (fabric?.raw?.sas_transport_available === true) {
      const enclosures = sortFabricNodesForLane(list(fabric.nodes).filter((node) => node.kind === "ses-enclosure" && !node.controller_id && !list(node.raw?.controller_ids).length));
      const slots = inventoryBaySlots(fabric).filter((slot) => !claimedSlots.has(slot));
      if (!enclosures.length && !slots.length) return "";
      return `
        <section class="fabric-dedicated-lane">
          <div class="warning-item muted compact">Controller attachment not read. SES enclosure and bay evidence is retained without guessed HBA membership.</div>
          <div class="fabric-stage"><span class="fabric-stage-title">${escapeHtml(copy.laneStages.enclosures)}</span><div class="fabric-node-grid">${renderNodeGrid(enclosures, 8, "No unaffiliated enclosures reported")}</div></div>
          <div class="fabric-stage"><span class="fabric-stage-title">${escapeHtml(copy.laneStages.bays)}</span><div class="fabric-bay-grid">${renderBayChips(slots, 120)}</div></div>
        </section>`;
    }
    if (fabric.platform !== "core" || !fabricCountsUnvouched(fabric)) return "";
    const slots = inventoryBaySlots(fabric).filter((slot) => !claimedSlots.has(slot));
    if (!slots.length) return "";
    const reason = fabricCountsIncomplete(fabric)
      ? "Some controller data was not read"
      : "Whether the controller data was read whole was not reported";
    return renderInventoryBayGroup(copy, slots, (noun) => `Not attached to a read controller. ${reason}, so these ${noun} come from the inventory.`);
  }

  function renderInventoryBayGroup(copy, slots, notice) {
    // Same location-aware noun as the controller lanes: Bays only when every
    // drawn member has an affirmative physical location. Unlocated rows are
    // disks only when each holds a confirmed disk, otherwise entries.
    const noun = inventoryRowNoun(slots);
    const caveat = noun === "entries" ? " Not every entry is confirmed to hold a disk." : "";
    const title = noun === "bays" ? copy.laneStages.bays : copy.laneStages.bays.replace("Bays", noun === "disks" ? "Disks" : "Entries");
    return `
      <section class="fabric-dedicated-lane">
        <div class="warning-item muted compact">${escapeHtml(`${notice(noun)}${caveat}`)}</div>
        <div class="fabric-stage">
          <span class="fabric-stage-title">${escapeHtml(title)}</span>
          <div class="fabric-bay-grid">${renderBayChips(slots, 120, { rowNoun: noun })}</div>
        </div>
      </section>
    `;
  }

  function renderImpactMode(fabric) {
    const paths = list(fabric.paths).slice().sort((left, right) => {
      const severity = window.SasFabricTopology?.comparePathSeverity(left.state, right.state) || 0;
      if (severity !== 0) {
        return severity;
      }
      return String(left.controller || "").localeCompare(String(right.controller || ""));
    });
    if (!paths.length) {
      return '<div class="warning-item muted compact">No path impact rows are available yet.</div>';
    }
    return `
      <div class="fabric-impact-grid">
        ${paths.map((path) => {
          const trace = traceById(path.id, fabric);
          const slots = sortedSlots(path.slots || trace?.slots);
          const summary = affectedSlotSummary(slots);
          const selected = state.selectedTraceId === path.id;
          return `
            <div class="fabric-impact-card status-${classToken(path.state)}${selected ? " is-selected" : ""}">
              <button type="button" class="fabric-node-card fabric-impact-card-head" data-fabric-trace="${escapeHtml(path.id)}">
                <span class="fabric-node-kind">${escapeHtml(path.controller_label || path.controller || "path")}</span>
                <strong>${escapeHtml(path.state || "unknown")}</strong>
                <span>${escapeHtml(`${slots.length} affected ${aggregateDiskNoun(slots)}${slots.length === 1 ? "" : "s"}`)}</span>
              </button>
              <div class="fabric-impact-facts">
                <span>Pools: ${escapeHtml(summary.pools.join(", ") || "n/a")}</span>
                <span>Vdevs: ${escapeHtml(summary.vdevs.join(", ") || "n/a")}</span>
                <span>Devices: ${escapeHtml(summary.devices.slice(0, 8).join(", ") || "n/a")}${summary.devices.length > 8 ? `, +${summary.devices.length - 8}` : ""}</span>
              </div>
              <div class="fabric-bay-grid compact">${renderBayChips(slots, 80, { modeTarget: "disk" })}</div>
            </div>
          `;
        }).join("")}
      </div>
    `;
  }

  function diskTraceHasDisk(trace) {
    const slotNumber = sortedSlots(trace?.slots)[0];
    const slot = slotByNumber(slotNumber);
    return Boolean(
      slot?.present !== false && (
        slot?.device_name ||
        slot?.serial ||
        slot?.multipath ||
        trace?.metrics?.device_name
      )
    );
  }

  function diskTraceSlots(fabric) {
    const bayTraces = list(fabric?.traces).filter((trace) => trace.kind === "bay");
    const allSlots = sortedSlots(bayTraces.flatMap((trace) => trace.slots));
    const diskSlots = sortedSlots(bayTraces
      .filter(diskTraceHasDisk)
      .flatMap((trace) => trace.slots));
    return diskSlots.length ? diskSlots : allSlots;
  }

  function selectedDiskTrace(fabric) {
    const traces = list(fabric?.traces);
    const tracesById = traceMap(fabric);
    const trace = selectedTrace();
    if (trace?.kind === "bay" && sortedSlots(trace.slots).length) {
      rememberDiskTrace(trace.id, fabric);
      return trace;
    }
    const node = selectedNode();
    if (node?.kind === "bay") {
      const baySlot = Number.isInteger(Number(node.slot)) ? Number(node.slot) : sortedSlots(node.related_slots)[0];
      const bayTrace = tracesById.get(`bay:${baySlot}`);
      if (bayTrace) {
        rememberDiskTrace(bayTrace.id, fabric);
        return bayTrace;
      }
    }
    const rememberedTrace = rememberedDiskTrace(fabric);
    if (rememberedTrace) {
      return rememberedTrace;
    }
    const candidateSlots = sortedSlots(trace?.slots || node?.related_slots);
    for (const slotNumber of candidateSlots) {
      const bayTrace = tracesById.get(`bay:${slotNumber}`);
      if (bayTrace) {
        rememberDiskTrace(bayTrace.id, fabric);
        return bayTrace;
      }
    }
    const fallbackTrace = traces.find((traceItem) => traceItem.kind === "bay" && diskTraceHasDisk(traceItem))
      || traces.find((traceItem) => traceItem.kind === "bay")
      || null;
    if (fallbackTrace) {
      rememberDiskTrace(fallbackTrace.id, fabric);
    }
    return fallbackTrace;
  }

  function backplaneZoneForSlot(slotNumber, fabric) {
    const zoneNode = Array.from(nodeMap(fabric).values()).find((node) => (
      node.kind === "enclosure" && sortedSlots(node.related_slots).includes(Number(slotNumber))
    ));
    if (zoneNode) {
      const slots = sortedSlots(zoneNode.related_slots);
      const start = slots[0] ?? Number(slotNumber);
      const end = slots[slots.length - 1] ?? Number(slotNumber);
      return {
        id: zoneNode.id,
        index: Number(zoneNode.raw?.index ?? zoneNode.metrics?.zone ?? 0),
        label: displayLabel(zoneNode),
        rawLabel: rawLabel(zoneNode),
        slots,
        range: zoneNode.raw?.range || (slots.length ? `Bays ${formatSlotLabel(start)}-${formatSlotLabel(end)}` : "Bays n/a"),
      };
    }
    return { id: "", index: null, label: "Enclosure not read", rawLabel: "Enclosure not read", slots: [], range: "Membership not read" };
  }

  function formatLinkSpeed(value) {
    if (!value) {
      return null;
    }
    const text = String(value);
    return /bps|gb|mb/i.test(text) ? text : `${text} Gbps`;
  }

  // Linked PHYs over reported PHYs. A null linked count was not read whole:
  // no fact rather than 0 (0 itself is a real, fully read count).
  function phyFact(linked, total, notRead = false) {
    if (notRead) return "not read";
    if (!Number.isInteger(linked)) return null;
    return total !== null && total !== undefined && total !== "" ? `${linked}/${total}` : String(linked);
  }

  function formatCountMap(value) {
    if (!value || typeof value !== "object" || Array.isArray(value)) {
      return null;
    }
    const entries = Object.entries(value)
      .filter(([, count]) => count !== null && count !== undefined && count !== "")
      .sort(([left], [right]) => left.localeCompare(right));
    return entries.length ? entries.map(([key, count]) => `${key}: ${count}`).join(", ") : null;
  }

  const DIAGNOSTIC_IMPACT_META = {
    error: {
      label: "Fault",
      glyph: "!",
      title: "Path-impacting fault or failed command",
    },
    warning: {
      label: "Warning",
      glyph: "~",
      title: "Warning, recovery, or non-critical condition",
    },
    info: {
      label: "Context",
      glyph: "i",
      title: "Supporting command or diagnostic context",
    },
  };

  const DIAGNOSTIC_CONFIDENCE_LABELS = {
    standard: "T10 standard",
    "standard-partial": "T10 partial",
    "vendor-reference": "Vendor ref",
    "vendor-reference-partial": "Vendor partial",
    observed: "Observed",
    unconfirmed: "Unconfirmed",
    none: "No decode",
  };

  function diagnosticSeverity(value) {
    const severity = classToken(value?.severity || value || "info");
    return DIAGNOSTIC_IMPACT_META[severity] ? severity : "info";
  }

  function diagnosticSeverityLabel(value) {
    const severity = diagnosticSeverity(value);
    return DIAGNOSTIC_IMPACT_META[severity].label;
  }

  function diagnosticImpactBadge(value) {
    const severity = diagnosticSeverity(value);
    const meta = DIAGNOSTIC_IMPACT_META[severity];
    return `
      <span class="fabric-diagnostic-impact severity-${escapeHtml(severity)}" title="${escapeHtml(meta.title)}">
        <b aria-hidden="true">${escapeHtml(meta.glyph)}</b>
        <span>${escapeHtml(meta.label)}</span>
      </span>
    `;
  }

  function diagnosticConfidenceValue(eventOrValue) {
    const confidence = typeof eventOrValue === "string"
      ? eventOrValue
      : eventOrValue?.decode_confidence || eventOrValue?.decoded?.decode_confidence;
    return confidence ? classToken(confidence) : "none";
  }

  function diagnosticSummary(value) {
    if (!value || typeof value !== "object") {
      return null;
    }
    if (value.operator_summary) {
      return value.operator_summary;
    }
    const errors = Number(value.error_count || 0);
    const retries = Number(value.retry_count || 0);
    const senses = Number(value.sense_count || 0);
    const ioc = Number(value.ioc_terminated_count || 0);
    if (!errors && !retries && !senses && !ioc) {
      return null;
    }
    return `${errors} errors / ${retries} retries / ${senses} sense / ${ioc} IOC`;
  }

  function diagnosticSenseSummary(value) {
    return formatCountMap(value?.sense_counts);
  }

  function diagnosticLoginfoSummary(value) {
    return formatCountMap(value?.loginfo_counts);
  }

  function diagnosticRecentSummary(value) {
    const events = diagnosticEventRows(value).slice(-3);
    if (!events.length) {
      return null;
    }
    return events.map((event) => [event.device, diagnosticEventLabel(event)].filter(Boolean).join(": ")).join(" | ");
  }

  function diagnosticEventLabel(event) {
    const decoded = event?.decoded || {};
    const operation = event?.operation || decoded.operation;
    if (operation) {
      const details = [
        event?.direction || decoded.direction,
        Number.isFinite(Number(event?.lba ?? decoded.lba)) ? `LBA ${event?.lba ?? decoded.lba}` : null,
        Number.isFinite(Number(event?.transfer_blocks ?? decoded.transfer_blocks))
          ? `${event?.transfer_blocks ?? decoded.transfer_blocks} blocks`
          : null,
        Number.isFinite(Number(event?.allocation_length ?? decoded.allocation_length))
          ? `alloc ${event?.allocation_length ?? decoded.allocation_length} bytes`
          : null,
        Number.isFinite(Number(event?.parameter_list_length ?? decoded.parameter_list_length))
          ? `params ${event?.parameter_list_length ?? decoded.parameter_list_length} bytes`
          : null,
      ].filter(Boolean).join(" / ");
      return details ? `${operation} (${details})` : operation;
    }
    return event?.label || decoded.label || event?.reason || event?.message || "kernel event";
  }

  function diagnosticConfidenceLabel(event) {
    const confidence = diagnosticConfidenceValue(event);
    return DIAGNOSTIC_CONFIDENCE_LABELS[confidence] || confidence.replace(/[-_]/g, " ");
  }

  function diagnosticImpactCounts(rows) {
    const counts = { error: 0, warning: 0, info: 0 };
    rows.forEach((event) => {
      counts[diagnosticSeverity(event)] += 1;
    });
    return counts;
  }

  function diagnosticPanelImpact(rows) {
    const counts = diagnosticImpactCounts(rows);
    if (counts.error) {
      return "error";
    }
    if (counts.warning) {
      return "warning";
    }
    return "info";
  }

  function renderDiagnosticImpactSummary(rows) {
    const counts = diagnosticImpactCounts(rows);
    const total = counts.error + counts.warning + counts.info;
    if (!total) {
      return "";
    }
    return `
      <div class="fabric-diagnostic-impact-strip" aria-label="Diagnostic event impact summary">
        ${["error", "warning", "info"].map((severity) => {
          const meta = DIAGNOSTIC_IMPACT_META[severity];
          return `
            <span class="fabric-diagnostic-impact-count severity-${escapeHtml(severity)}" title="${escapeHtml(meta.title)}">
              ${diagnosticImpactBadge(severity)}
              <em>${escapeHtml(formatValue(counts[severity]))}</em>
            </span>
          `;
        }).join("")}
      </div>
    `;
  }

  function diagnosticFindingChips(value) {
    const findings = list(value?.top_findings).slice(0, 4);
    if (findings.length) {
      return findings.map((finding) => {
        const severity = diagnosticSeverity(finding);
        return `
        <span class="fabric-diagnostic-chip severity-${severity}">
          ${diagnosticImpactBadge(severity)}
          <strong>${escapeHtml(finding.label || finding.family || "Finding")}</strong>
          <em>${escapeHtml(formatValue(finding.count || 0))}</em>
        </span>
      `;
      }).join("");
    }
    const families = value?.fault_family_counts || {};
    return Object.entries(families).slice(0, 4).map(([family, count]) => `
      <span class="fabric-diagnostic-chip">
        ${diagnosticImpactBadge("info")}
        <strong>${escapeHtml(family.replace(/_/g, " "))}</strong>
        <em>${escapeHtml(formatValue(count))}</em>
      </span>
    `).join("");
  }

  function diagnosticLikelyLayers(value) {
    return list(value?.top_findings)
      .map((finding) => finding.likely_layer)
      .filter(Boolean)
      .filter((item, index, items) => items.indexOf(item) === index)
      .slice(0, 3)
      .join(" + ");
  }

  function renderDiagnosticEvent(event) {
    const decoded = event?.decoded || {};
    const severity = diagnosticSeverity(event);
    const confidence = diagnosticConfidenceValue(event);
    const meta = [
      event?.event_type,
      event?.device,
      event?.target ? `target ${event.target}` : null,
      event?.loginfo ? `loginfo ${event.loginfo}` : null,
      event?.opcode || decoded.opcode,
      (event?.service_action || decoded.service_action) ? `SA ${event?.service_action || decoded.service_action}` : null,
      event?.log_page || decoded.log_page,
      (event?.asc || decoded.asc) ? `ASC ${event?.asc || decoded.asc}` : null,
    ].filter(Boolean).join(" / ");
    const details = [
      event?.likely_layer || decoded.likely_layer,
      event?.direction || decoded.direction,
      Number.isFinite(Number(event?.lba ?? decoded.lba)) ? `LBA ${event?.lba ?? decoded.lba}` : null,
      Number.isFinite(Number(event?.transfer_blocks ?? decoded.transfer_blocks))
        ? `${event?.transfer_blocks ?? decoded.transfer_blocks} blocks`
        : null,
      Number.isFinite(Number(event?.allocation_length ?? decoded.allocation_length))
        ? `allocation ${event?.allocation_length ?? decoded.allocation_length} bytes`
        : null,
      Number.isFinite(Number(event?.parameter_list_length ?? decoded.parameter_list_length))
        ? `parameter list ${event?.parameter_list_length ?? decoded.parameter_list_length} bytes`
        : null,
      event?.log_page_control_label || decoded.log_page_control_label,
    ].filter(Boolean).join(" / ");
    return `
      <li class="fabric-diagnostic-event severity-${severity}">
        <div class="fabric-diagnostic-event-title">
          ${diagnosticImpactBadge(severity)}
          <strong>${escapeHtml(diagnosticEventLabel(event))}</strong>
          ${confidence === "none" ? "" : `<span class="fabric-diagnostic-confidence confidence-${escapeHtml(confidence)}">${escapeHtml(diagnosticConfidenceLabel(event))}</span>`}
        </div>
        ${meta ? `<span>${escapeHtml(meta)}</span>` : ""}
        ${details ? `<small>${escapeHtml(details)}</small>` : ""}
        ${(event?.description || decoded.description) ? `<small>${escapeHtml(event?.description || decoded.description)}</small>` : ""}
        ${(event?.decoder_note || decoded.decoder_note) ? `<small>${escapeHtml(event?.decoder_note || decoded.decoder_note)}</small>` : ""}
      </li>
    `;
  }

  function diagnosticEventRows(diagnostics) {
    const tableRows = list(diagnostics?.event_table?.rows);
    if (tableRows.length) {
      return tableRows;
    }
    return list(diagnostics?.recent_events);
  }

  function diagnosticTableKey(diagnostics, scopeLabel = "", panelInstanceIdentity = "") {
    const rows = diagnosticEventRows(diagnostics);
    const first = rows[0]?.event_id || rows[0]?.id || "first";
    const last = rows[rows.length - 1]?.event_id || rows[rows.length - 1]?.id || "last";
    const scope = [
      scopeLabel,
      panelInstanceIdentity,
      list(diagnostics?.devices),
      list(diagnostics?.targets),
      diagnostics?.event_count,
      first,
      last,
    ];
    return `diagnostic-${encodeURIComponent(JSON.stringify(scope))}`;
  }

  function diagnosticTableState(key) {
    if (!state.diagnosticTables[key]) {
      state.diagnosticTables[key] = {
        page: 1,
        filter: "",
        type: "all",
        severity: "all",
        confidence: "all",
        open: false,
      };
    }
    return state.diagnosticTables[key];
  }

  function diagnosticEventTypeLabel(type) {
    return formatKind(String(type || "event").replace(/_/g, "-"));
  }

  function diagnosticEventTime(event) {
    if (event?.timestamp || event?.timestamp_raw) {
      return event.timestamp || event.timestamp_raw;
    }
    if (event?.event_id) {
      return `#${String(event.event_id).replace(/^.*?(\d+)$/, "$1")}`;
    }
    if (Number.isFinite(Number(event?.sequence))) {
      return `#${String(Number(event.sequence) + 1).padStart(4, "0")}`;
    }
    return "-";
  }

  function diagnosticEventTimeTitle(event) {
    if (event?.timestamp || event?.timestamp_raw) {
      return "Source timestamp";
    }
    return "The kernel log has no timestamps; this is the position in the log.";
  }

  function diagnosticRowSearchText(event) {
    const values = [
      diagnosticEventTime(event),
      event?.event_type,
      diagnosticEventLabel(event),
      diagnosticSeverityLabel(event),
      diagnosticConfidenceLabel(event),
      event?.controller,
      event?.device,
      event?.target,
      event?.loginfo,
      event?.asc,
      event?.opcode,
      event?.service_action,
      event?.service_action_label,
      event?.log_page,
      event?.log_page_control_label,
      event?.decode_confidence,
      event?.message,
      event?.likely_layer,
      event?.family,
    ];
    return values.filter(Boolean).join(" ").toLowerCase();
  }

  function filteredDiagnosticEventRows(rows, tableState) {
    const filter = String(tableState.filter || "").trim().toLowerCase();
    const type = String(tableState.type || "all");
    const severity = String(tableState.severity || "all");
    const confidence = String(tableState.confidence || "all");
    return rows.filter((event) => {
      if (type !== "all" && String(event?.event_type || "event") !== type) {
        return false;
      }
      if (severity !== "all" && diagnosticSeverity(event) !== severity) {
        return false;
      }
      if (confidence !== "all" && diagnosticConfidenceValue(event) !== confidence) {
        return false;
      }
      return !filter || diagnosticRowSearchText(event).includes(filter);
    });
  }

  function diagnosticEventTypeOptions(rows) {
    const counts = new Map();
    rows.forEach((event) => {
      const type = String(event?.event_type || "event");
      counts.set(type, (counts.get(type) || 0) + 1);
    });
    return Array.from(counts.entries()).sort(([left], [right]) => left.localeCompare(right));
  }

  function diagnosticSeverityOptions(rows) {
    const counts = diagnosticImpactCounts(rows);
    return ["error", "warning", "info"].map((severity) => [severity, counts[severity] || 0]);
  }

  function diagnosticConfidenceOptions(rows) {
    const counts = new Map();
    rows.forEach((event) => {
      const confidence = diagnosticConfidenceValue(event);
      counts.set(confidence, (counts.get(confidence) || 0) + 1);
    });
    const order = ["standard", "standard-partial", "vendor-reference", "vendor-reference-partial", "observed", "unconfirmed", "none"];
    return Array.from(counts.entries()).sort(([left], [right]) => {
      const leftIndex = order.indexOf(left);
      const rightIndex = order.indexOf(right);
      if (leftIndex !== -1 || rightIndex !== -1) {
        return (leftIndex === -1 ? order.length : leftIndex) - (rightIndex === -1 ? order.length : rightIndex);
      }
      return left.localeCompare(right);
    });
  }

  function diagnosticPageNumbers(page, pageCount) {
    if (pageCount <= 7) {
      return Array.from({ length: pageCount }, (_, index) => index + 1);
    }
    const pages = new Set([1, pageCount, page - 1, page, page + 1]);
    if (page <= 3) {
      pages.add(2);
      pages.add(3);
      pages.add(4);
    }
    if (page >= pageCount - 2) {
      pages.add(pageCount - 1);
      pages.add(pageCount - 2);
      pages.add(pageCount - 3);
    }
    return Array.from(pages)
      .filter((item) => item >= 1 && item <= pageCount)
      .sort((left, right) => left - right);
  }

  function renderDiagnosticPageButtons(key, page, pageCount) {
    const pages = diagnosticPageNumbers(page, pageCount);
    const buttons = [];
    let previous = 0;
    pages.forEach((pageNumber) => {
      if (previous && pageNumber - previous > 1) {
        buttons.push('<span class="fabric-diagnostic-page-gap">...</span>');
      }
      buttons.push(`
        <button type="button" class="fabric-diagnostic-page-button${pageNumber === page ? " is-active" : ""}" data-fabric-diagnostic-page="${escapeHtml(String(pageNumber))}" data-fabric-diagnostic-key="${escapeHtml(key)}" aria-current="${pageNumber === page ? "page" : "false"}">
          ${escapeHtml(pageNumber)}
        </button>
      `);
      previous = pageNumber;
    });
    return buttons.join("");
  }

  function renderDiagnosticTableStatus({ start, end, total, filteredTotal, hasFilter, hasSourceTimestamps }) {
    return `
      <strong>${escapeHtml(`Showing ${formatValue(start)}-${formatValue(end)} of ${formatValue(filteredTotal)} recent events`)}</strong>
      <small>${escapeHtml(hasFilter
        ? `${formatValue(filteredTotal)} matches in the listed events; ${formatValue(total)} in the kernel log.`
        : `${formatValue(total)} events in the kernel log; the newest ${formatValue(filteredTotal)} are listed here. Filters search only these.`)}</small>
      ${hasSourceTimestamps ? "" : '<small>The kernel log has no timestamps; events are listed in log order.</small>'}
    `;
  }

  function renderDiagnosticTablePagination({ key, page, pageCount, pageSize }) {
    return `
      <button type="button" data-fabric-diagnostic-page="prev" data-fabric-diagnostic-key="${escapeHtml(key)}" aria-label="Previous event page" title="Previous event page"${page <= 1 ? " disabled" : ""}>&lt;</button>
      ${renderDiagnosticPageButtons(key, page, pageCount)}
      <button type="button" data-fabric-diagnostic-page="next" data-fabric-diagnostic-key="${escapeHtml(key)}" aria-label="Next event page" title="Next event page"${page >= pageCount ? " disabled" : ""}>&gt;</button>
      <span>${escapeHtml(`Page ${formatValue(page)} of ${formatValue(pageCount)} / ${formatValue(pageSize)} per page`)}</span>
    `;
  }

  function renderDiagnosticTableControls({
    key,
    page,
    pageCount,
    pageSize,
    start,
    end,
    total,
    filteredTotal,
    filter,
    type,
    severity,
    confidence,
    typeOptions,
    severityOptions,
    confidenceOptions,
    hasSourceTimestamps,
  }) {
    const hasFilter = String(filter || "").trim() || type !== "all" || severity !== "all" || confidence !== "all";
    const typeSelectOptions = [
      `<option value="all"${type === "all" ? " selected" : ""}>All types</option>`,
      ...typeOptions.map(([eventType, count]) => `
        <option value="${escapeHtml(eventType)}"${type === eventType ? " selected" : ""}>${escapeHtml(diagnosticEventTypeLabel(eventType))} (${escapeHtml(formatValue(count))})</option>
      `),
    ].join("");
    const severitySelectOptions = [
      `<option value="all"${severity === "all" ? " selected" : ""}>All impacts</option>`,
      ...severityOptions.map(([optionSeverity, count]) => `
        <option value="${escapeHtml(optionSeverity)}"${severity === optionSeverity ? " selected" : ""}>${escapeHtml(diagnosticSeverityLabel(optionSeverity))} (${escapeHtml(formatValue(count))})</option>
      `),
    ].join("");
    const confidenceSelectOptions = [
      `<option value="all"${confidence === "all" ? " selected" : ""}>All evidence</option>`,
      ...confidenceOptions.map(([optionConfidence, count]) => `
        <option value="${escapeHtml(optionConfidence)}"${confidence === optionConfidence ? " selected" : ""}>${escapeHtml(diagnosticConfidenceLabel(optionConfidence))} (${escapeHtml(formatValue(count))})</option>
      `),
    ].join("");
    return `
      <div class="fabric-diagnostic-table-controls">
        <div class="fabric-diagnostic-table-status" data-fabric-diagnostic-status>
          ${renderDiagnosticTableStatus({ start, end, total, filteredTotal, hasFilter, hasSourceTimestamps })}
        </div>
        <label>
          <span>Filter</span>
          <input type="search" value="${escapeHtml(filter || "")}" placeholder="finding, device, target, code" data-fabric-diagnostic-filter-key="${escapeHtml(key)}">
        </label>
        <label>
          <span>Type</span>
          <select data-fabric-diagnostic-type-key="${escapeHtml(key)}">${typeSelectOptions}</select>
        </label>
        <label>
          <span>Impact</span>
          <select data-fabric-diagnostic-severity-key="${escapeHtml(key)}">${severitySelectOptions}</select>
        </label>
        <label>
          <span>Evidence</span>
          <select data-fabric-diagnostic-confidence-key="${escapeHtml(key)}">${confidenceSelectOptions}</select>
        </label>
        <div class="fabric-diagnostic-pagination" data-fabric-diagnostic-pagination aria-label="Diagnostic event pages">
          ${renderDiagnosticTablePagination({ key, page, pageCount, pageSize })}
        </div>
      </div>
    `;
  }

  function renderDiagnosticTableRow(event) {
    const severity = diagnosticSeverity(event);
    const confidence = diagnosticConfidenceValue(event);
    const scope = [event?.controller, event?.device, event?.target ? `target ${event.target}` : null]
      .filter(Boolean)
      .join(" / ");
    const code = [
      event?.loginfo ? `loginfo ${event.loginfo}` : null,
      event?.asc ? `ASC ${event.asc}` : null,
      event?.opcode,
      event?.service_action ? `SA ${event.service_action}` : null,
      event?.log_page,
    ]
      .filter(Boolean)
      .join(" / ");
    return `
      <tr class="severity-${severity}">
        <td title="${escapeHtml(diagnosticEventTimeTitle(event))}">${escapeHtml(diagnosticEventTime(event))}</td>
        <td>${diagnosticImpactBadge(severity)}</td>
        <td>${escapeHtml(event?.event_type || "event")}</td>
        <td>${escapeHtml(diagnosticEventLabel(event))}</td>
        <td>${escapeHtml(scope || "-")}</td>
        <td>${escapeHtml(code || "-")}</td>
        <td><span class="fabric-diagnostic-confidence confidence-${escapeHtml(confidence)}">${escapeHtml(diagnosticConfidenceLabel(event))}</span></td>
      </tr>
    `;
  }

  function diagnosticTablePresentation(diagnostics, tableState, key = diagnosticTableKey(diagnostics)) {
    const eventRows = diagnosticEventRows(diagnostics);
    const table = diagnostics.event_table || {};
    const pageSize = Math.max(1, Math.min(Number(table.page_size || 25), 100));
    const total = Number(table.total_count || eventRows.length || 0);
    const filteredRows = filteredDiagnosticEventRows([...eventRows].reverse(), tableState);
    const pageCount = Math.max(1, Math.ceil(filteredRows.length / pageSize));
    tableState.page = Math.max(1, Math.min(Number(tableState.page || 1), pageCount));
    const pageStartIndex = (tableState.page - 1) * pageSize;
    const tableRows = filteredRows.slice(pageStartIndex, pageStartIndex + pageSize);
    return {
      key,
      page: tableState.page,
      pageCount,
      pageSize,
      start: filteredRows.length ? pageStartIndex + 1 : 0,
      end: pageStartIndex + tableRows.length,
      total,
      filteredTotal: filteredRows.length,
      filter: tableState.filter,
      type: tableState.type,
      severity: tableState.severity,
      confidence: tableState.confidence,
      typeOptions: diagnosticEventTypeOptions(eventRows),
      severityOptions: diagnosticSeverityOptions(eventRows),
      confidenceOptions: diagnosticConfidenceOptions(eventRows),
      hasSourceTimestamps: eventRows.some((event) => event?.timestamp || event?.timestamp_raw),
      hasFilter: Boolean(
        String(tableState.filter || "").trim()
        || tableState.type !== "all"
        || tableState.severity !== "all"
        || tableState.confidence !== "all"
      ),
      eventRows,
      tableRows,
    };
  }

  function renderDiagnosticTableRows(presentation) {
    return presentation.tableRows.length
      ? presentation.tableRows.map(renderDiagnosticTableRow).join("")
      : '<tr><td colspan="7">No events match the current filter.</td></tr>';
  }

  function refreshDiagnosticTable(key, details) {
    const diagnostics = state.diagnosticPayloads[key];
    if (!diagnostics || !details) {
      return false;
    }
    const presentation = diagnosticTablePresentation(diagnostics, diagnosticTableState(key), key);
    const status = details.querySelector("[data-fabric-diagnostic-status]");
    const pagination = details.querySelector("[data-fabric-diagnostic-pagination]");
    const body = details.querySelector("tbody");
    if (!status || !pagination || !body) {
      return false;
    }
    status.innerHTML = renderDiagnosticTableStatus(presentation);
    pagination.innerHTML = renderDiagnosticTablePagination(presentation);
    body.innerHTML = renderDiagnosticTableRows(presentation);
    return true;
  }

  // shared: the events are the whole controller's, not this disk's.
  function renderDiagnosticEvidencePanel(diagnostics, scopeLabel = "", panelInstanceIdentity = "", shared = null) {
    if (!diagnostics || typeof diagnostics !== "object" || !Number(diagnostics.event_count || 0)) {
      return "";
    }
    const table = diagnostics.event_table || {};
    const tableKey = diagnosticTableKey(diagnostics, scopeLabel, panelInstanceIdentity);
    const tableState = diagnosticTableState(tableKey);
    const presentation = diagnosticTablePresentation(diagnostics, tableState, tableKey);
    const eventRows = presentation.eventRows;
    const events = eventRows.slice(-5).reverse();
    const sampleCount = Number(table.sample_count || eventRows.length || 0);
    state.diagnosticPayloads[tableKey] = diagnostics;
    const layers = diagnosticLikelyLayers(diagnostics);
    const summary = diagnostics.operator_summary || diagnosticSummary(diagnostics);
    const panelImpact = shared ? "info" : diagnosticPanelImpact(eventRows);
    const rawRows = [
      ["Targets", list(diagnostics.targets).join(", ")],
      ["Devices", list(diagnostics.devices).join(", ")],
      ["Sense", diagnosticSenseSummary(diagnostics)],
      ["Loginfo", diagnosticLoginfoSummary(diagnostics)],
      ["Operations", formatCountMap(diagnostics.operation_counts)],
    ].filter(([, value]) => value);
    const rawKey = `${tableKey}:raw`;
    return `${shared ? `<div class="warning-item muted compact">${escapeHtml(shared.note)}</div>` : ""}
      <details class="fabric-diagnostic-evidence impact-${escapeHtml(panelImpact)}"${state.openEvidencePanels.has(tableKey) ? " open" : ""} data-fabric-evidence-key="${escapeHtml(tableKey)}">
        <summary class="fabric-diagnostic-evidence-head">
          <span class="fabric-stage-title">${shared ? `Controller events: ${escapeHtml(shared.controller)}` : "Fault Evidence"}</span>
          <strong>${escapeHtml(summary || `${diagnostics.event_count} kernel events`)}</strong>
          ${shared ? `<small>Affected disks: ${escapeHtml(shared.disks)}</small>` : scopeLabel ? `<small>Path leg: ${escapeHtml(scopeLabel)}</small>` : ""}
          ${layers ? `<small>Likely layer: ${escapeHtml(layers)}</small>` : ""}
        </summary>
        <div class="fabric-diagnostic-evidence-body">
          ${renderDiagnosticImpactSummary(eventRows)}
          <div class="fabric-diagnostic-chips">
            ${diagnosticFindingChips(diagnostics)}
          </div>
          ${events.length ? `<ol class="fabric-diagnostic-events">${events.map(renderDiagnosticEvent).join("")}</ol>` : ""}
          ${rawRows.length ? `
            <details class="fabric-diagnostic-raw"${state.openEvidencePanels.has(rawKey) ? " open" : ""} data-fabric-evidence-key="${escapeHtml(rawKey)}">
              <summary>Raw decoded buckets</summary>
              <div>
                ${rawRows.map(([label, value]) => `<span><em>${escapeHtml(label)}</em>${escapeHtml(formatValue(value))}</span>`).join("")}
              </div>
            </details>
          ` : ""}
          ${eventRows.length ? `
            <details class="fabric-diagnostic-raw"${tableState.open ? " open" : ""} data-fabric-diagnostic-table-key="${escapeHtml(tableKey)}">
              <summary>Recent event sample (${escapeHtml(formatValue(sampleCount))} of ${escapeHtml(formatValue(presentation.total))})</summary>
              ${renderDiagnosticTableControls(presentation)}
              <div class="fabric-diagnostic-table-wrap" role="region" aria-label="Recent event sample" tabindex="0" data-fabric-diagnostic-scroll-key="${escapeHtml(tableKey)}">
                <table class="fabric-diagnostic-table">
                  <thead>
                    <tr><th>Time / Order</th><th>Impact</th><th>Type</th><th>Finding</th><th>Scope</th><th>Code</th><th>Evidence</th></tr>
                  </thead>
                  <tbody>${renderDiagnosticTableRows(presentation)}</tbody>
                </table>
              </div>
            </details>
          ` : ""}
        </div>
      </details>
    `;
  }

  // CORE expander PHY error counters read over SMP (#941). A counter the app
  // could not read is unknown, never zero.
  function expanderPhyErrorText(phy) {
    const counterState = phy?.counter_state;
    if (!counterState) return null;
    // A row read in part names the counters it did not read; the others count.
    const partlyRead = Array.isArray(phy.not_read) ? phy.not_read : null;
    const counters = [
      ["invalid dword", "invalid_dword_count"],
      ["disparity", "running_disparity_error_count"],
      ["loss of sync", "loss_of_dword_synchronization_count"],
      ["reset problem", "phy_reset_problem_count"],
    ].map(([label, key]) => [label, Number.isSafeInteger(phy[key]) && phy[key] >= 0
      && (counterState === "measured" || (partlyRead && !partlyRead.includes(key))) ? phy[key] : null]);
    if (counters.every(([, value]) => value === null)) {
      return counterState === "permission_denied" ? "Not available (permission not granted)" : "Unknown";
    }
    return counters.map(([label, value]) => `${label} ${value === 4294967295 ? "saturated" : value ?? "not read"}`).join(", ");
  }

  function expanderPhyForDevice(expanderNode, mprDevice) {
    const handle = String(mprDevice?.handle || "");
    if (!handle) {
      return null;
    }
    return list(expanderNode?.raw?.phys).find((phy) => String(phy.dev_handle || "") === handle) || null;
  }

  function tooltipText(rows) {
    return rows
      .filter(([, value]) => value !== null && value !== undefined && value !== "")
      .map(([label, value]) => `${label}: ${formatValue(value)}`)
      .join("\n");
  }

  function controllerNameFromId(controllerId) {
    return String(controllerId || "").replace(/^controller:/, "") || null;
  }

  function branchSeedsForDiskTrace(trace, fabric) {
    const nodes = nodeMap(fabric);
    const seeds = [];
    const seen = new Set();
    const addSeed = (seed) => {
      const key = [
        seed.controller || controllerNameFromId(seed.controller_id),
        classToken(seed.state || seed.pathNode?.status || seed.mprDevice?.state),
        seed.device_name || seed.mprDevice?.member_device_name || "",
        seed.expanderNode?.id || "",
      ].join(":");
      if (seen.has(key)) {
        return;
      }
      seen.add(key);
      seeds.push(seed);
    };
    list(trace.metrics?.path_states).forEach((pathState) => addSeed({
      controller: pathState.controller,
      state: pathState.state,
      device_name: pathState.device_name,
      pathState,
    }));
    list(trace.metrics?.mpr_devices).forEach((mprDevice) => addSeed({
      controller: mprDevice.controller,
      state: mprDevice.state,
      device_name: mprDevice.member_device_name,
      mprDevice,
    }));
    if (!seeds.length) {
      list(trace.node_ids)
        .map((nodeId) => nodes.get(nodeId))
        .filter((node) => node?.kind === "path")
        .forEach((pathNode) => addSeed({
          controller_id: pathNode.controller_id,
          controller: controllerNameFromId(pathNode.controller_id),
          state: pathNode.status,
          pathNode,
        }));
    }
    if (!seeds.length) {
      list(trace.node_ids)
        .map((nodeId) => nodes.get(nodeId))
        .filter((node) => node?.kind === "controller")
        .forEach((controllerNode) => {
          const expanders = list(trace.node_ids)
            .map((nodeId) => nodes.get(nodeId))
            .filter((node) => node?.kind === "expander" && node.controller_id === controllerNode.id);
          if (!expanders.length) {
            addSeed({
              controller_id: controllerNode.id,
              controller: displayLabel(controllerNode) || controllerNameFromId(controllerNode.id),
              state: controllerNode.status || "reported",
              controllerNode,
            });
            return;
          }
          expanders.forEach((expanderNode) => addSeed({
            controller_id: controllerNode.id,
            controller: displayLabel(controllerNode) || controllerNameFromId(controllerNode.id),
            state: controllerNode.status || "reported",
            controllerNode,
            expanderNode,
          }));
        });
    }
    return seeds.length ? seeds : [{}];
  }

  function branchMprDevice(seed, trace) {
    const mprDevices = list(trace.metrics?.mpr_devices);
    const controller = seed.controller || controllerNameFromId(seed.controller_id);
    const stateName = classToken(seed.state || seed.pathState?.state || seed.pathNode?.status || seed.mprDevice?.state);
    if (list(seed.pathState?.not_read).includes("controller")) return null;
    if (seed.mprDevice) {
      return seed.mprDevice;
    }
    // A seed that names its device takes only that member's own row: another
    // port on the same controller is a different path (#1471).
    const ownRow = (device) => device.controller === controller
      && (!seed.device_name || device.member_device_name === seed.device_name);
    return mprDevices.find((device) => ownRow(device) && classToken(device.state) === stateName)
      || (seed.device_name ? mprDevices.find(ownRow) : mprDevices.find((device) => device.controller === controller))
      || null;
  }

  function ownDirectPath(seed, trace) {
    return Boolean(seed.device_name) && list(trace.evidence).includes("sesutil map shared bay");
  }

  // A named member's port detail is its own MPR row or not read, whether or
  // not another path of the bay has a row (the producer's own-evidence rule).
  function branchPortNotRead(seed, mprDevice, trace) {
    return Boolean(seed.device_name) && !mprDevice;
  }

  // Bay-level reachability is not a path identity, for cards or faults.
  function branchControllerContext(seed, mprDevice, trace, fabric) {
    const unread = list(seed.pathState?.not_read).includes("controller");
    const name = unread ? null : seed.controller || mprDevice?.controller || controllerNameFromId(seed.controller_id);
    const id = name ? `controller:${name}` : "";
    const direct = ownDirectPath(seed, trace);
    const ownState = seed.pathState?.state;
    const ownPath = nodeMap(fabric).get(seed.pathState?.path_id || (name && ownState ? `path:${name}:${classToken(ownState)}` : ""));
    const node = unread || (direct && !ownPath) ? null : nodeMap(fabric).get(id) || seed.controllerNode
      || (direct ? null : firstTraceNode(trace, fabric, (item) => item?.kind === "controller"));
    return { unread, name, id, node };
  }

  function firstTraceNode(trace, fabric, predicate) {
    const nodes = nodeMap(fabric);
    return list(trace.node_ids).map((nodeId) => nodes.get(nodeId)).find(predicate) || null;
  }

  function compactDeviceLabel(value, limit = 38) {
    const text = String(value || "").trim();
    if (!text) {
      return "";
    }
    const leaf = text
      .replace(/^.*\/disk\/by-id\//, "")
      .replace(/^disk\/by-id\//, "")
      .replace(/^(scsi-|ata-|nvme-|wwn-)/i, "");
    if (leaf.length <= limit) {
      return leaf;
    }
    const head = Math.max(12, Math.floor((limit - 3) * 0.62));
    const tail = Math.max(8, limit - head - 3);
    return `${leaf.slice(0, head)}...${leaf.slice(-tail)}`;
  }

  function diskPathLabels(copy, linuxSes, storageFabric) {
    return {
      host: "Host",
      source: linuxSes ? "SES Source" : storageFabric ? "Storage Source" : "HBA",
      path: linuxSes ? "SES Link" : storageFabric ? "Storage Path" : "SAS Link",
      enclosure: linuxSes ? "SES Enclosure" : storageFabric ? "View / Enclosure" : "Expander / SES",
      backplane: "Backplane",
      pool: "Pool",
      vdev: "Vdev",
      disk: "Disk",
      ...(copy.diskLabels || {}),
    };
  }

  function renderDiskPathCard({ kind, title, subtitle = "", facts = [], hoverFacts = [], status = "", nodeId = "", traceId = "", modeTarget = "", extra = "" }) {
    const selected = (nodeId && state.selectedNodeId === nodeId) || (traceId && state.selectedTraceId === traceId);
    const actionAttribute = nodeId
      ? `data-fabric-node="${escapeHtml(nodeId)}"`
      : (traceId ? `data-fabric-trace="${escapeHtml(traceId)}"` : "");
    const modeTargetAttribute = actionAttribute && modeIds.has(modeTarget)
      ? ` data-fabric-mode-target="${escapeHtml(modeTarget)}"`
      : "";
    const tagName = actionAttribute ? "button" : "div";
    const typeAttribute = tagName === "button" ? ' type="button"' : "";
    const summaryText = tooltipText([["Layer", kind], ["Name", title], ["Context", subtitle]]);
    const titleAttribute = summaryText ? ` title="${escapeHtml(summaryText)}"` : "";
    const visibleFacts = facts.filter(([, value]) => value !== null && value !== undefined && value !== "");
    const detailFacts = [
      ...visibleFacts.slice(6),
      ...hoverFacts.filter(([, value]) => value !== null && value !== undefined && value !== ""),
    ];
    const factRows = renderDiskPathFactRows(visibleFacts.slice(0, 6));
    const detailRows = renderDiskPathFactRows(detailFacts);
    return `
      <div class="disk-path-card-cell">
        <${tagName}${typeAttribute} class="disk-path-card status-${classToken(status)}${selected ? " is-selected" : ""} ${extra}" ${actionAttribute}${modeTargetAttribute}${titleAttribute}>
          <span class="disk-path-kind">${escapeHtml(kind)}</span>
          <strong>${escapeHtml(title || "n/a")}</strong>
          ${subtitle ? `<small>${escapeHtml(subtitle)}</small>` : ""}
          ${factRows ? `<div class="disk-path-facts">${factRows}</div>` : ""}
        </${tagName}>
        ${detailRows ? `
          <details class="disk-path-card-details">
            <summary>More details (${detailFacts.length})</summary>
            <div class="disk-path-facts">${detailRows}</div>
          </details>
        ` : ""}
      </div>
    `;
  }

  function renderDiskPathFactRows(rows) {
    return rows.map(([label, value]) => `
        <span><em>${escapeHtml(label)}</em>${escapeHtml(formatValue(value))}</span>
      `).join("");
  }

  function renderDiskPathBayChip(slotNumber, activeSlotNumber, slotSet) {
    if (!Number.isInteger(slotNumber)) {
      return '<span class="fabric-bay-chip disk-path-bay-placeholder" aria-hidden="true"></span>';
    }
    const slot = slotByNumber(slotNumber);
    const selected = Number(slotNumber) === Number(activeSlotNumber);
    const enabled = slotSet.has(slotNumber);
    const title = [slot?.device_name, slot?.serial, slot?.pool_name, slot?.vdev_name].filter(Boolean).join(" / ");
    return `
      <button type="button" class="fabric-bay-chip${selected ? " is-selected" : ""}${enabled ? "" : " is-unavailable"}" data-fabric-trace="bay:${slotNumber}" title="${escapeHtml(title || diskLocation(slotNumber).label)}"${enabled ? "" : " disabled"}>
        ${escapeHtml(formatSlotLabel(slotNumber))}
      </button>
    `;
  }

  function renderDiskPathBayPicker(fabric, activeSlotNumber) {
    const slots = diskTraceSlots(fabric);
    if (!slots.length) {
      return '<span class="fabric-empty-note">No disk bay traces</span>';
    }
    const slotSet = new Set(sortedSlots(slots));
    const layoutRows = slotLayoutRows().filter((row) => row.some((slotNumber) => Number.isInteger(slotNumber)));
    if (!layoutRows.length) {
      return sortedSlots(slots).map((slotNumber) => renderDiskPathBayChip(slotNumber, activeSlotNumber, slotSet)).join("");
    }
    return `
      <div class="disk-path-bay-layout">
        ${layoutRows.map((row) => `
          <div class="disk-path-bay-row">
            ${splitLayoutRow(row).map((group, groupIndex, groups) => `
              <div class="disk-path-bay-group" style="--disk-path-bay-columns: ${group.length}">
                ${group.map((slotNumber) => renderDiskPathBayChip(slotNumber, activeSlotNumber, slotSet)).join("")}
              </div>
              ${groupIndex < groups.length - 1 ? '<span class="disk-path-bay-divider" aria-hidden="true"></span>' : ""}
            `).join("")}
          </div>
        `).join("")}
      </div>
    `;
  }

  // The disk's own kernel events, or that it has none. With events on its
  // controller the log was read; without its port row the disk's were not.
  function linkEventText(mprDevice, controllerDiagnostics) {
    return diagnosticSummary(mprDevice?.diagnostics)
      || (!Number(controllerDiagnostics?.event_count || 0) ? null : mprDevice?.diagnostics ? "none logged" : "not read");
  }

  function diskPathBranchEvidence(seed, trace, fabric) {
    const mprDevice = branchMprDevice(seed, trace);
    const { name, node } = branchControllerContext(seed, mprDevice, trace, fabric);
    const controllerDiagnostics = node?.metrics?.kernel_diagnostics || node?.raw?.kernel_diagnostics;
    const scopeLabel = [
      name || "not read",
      seed.state || seed.pathState?.state || seed.pathNode?.status || mprDevice?.state || "unknown",
      mprDevice?.member_device_name || seed.device_name,
    ].filter(Boolean).join(" ");
    const panelIdentity = seed.expanderNode?.id || "";
    if (Number(mprDevice?.diagnostics?.event_count || 0)) {
      return renderDiagnosticEvidencePanel(mprDevice.diagnostics, scopeLabel, panelIdentity);
    }
    if (!diagnosticScore(controllerDiagnostics)) return "";
    return renderDiagnosticEvidencePanel(controllerDiagnostics, scopeLabel, panelIdentity, {
      note: `Kernel events for this disk on ${scopeLabel}: ${linkEventText(mprDevice, controllerDiagnostics)}.`,
      controller: displayLabel(node) || name,
      disks: diagnosticDiskNames(controllerDiagnostics, fabric),
    });
  }

  function renderDiskPathBranch(seed, trace, fabric, slotNumber) {
    const copy = fabricViewCopy(fabric);
    const linuxSes = copy.kind === "linux_ses";
    const storageFabric = copy.storageFabric && !linuxSes && copy.kind !== "core_sas";
    const labels = diskPathLabels(copy, linuxSes, storageFabric);
    const nodes = nodeMap(fabric);
    const slot = slotByNumber(slotNumber);
    const smartSummary = smartSummaryForSlot(slotNumber);
    const smartEntry = smartSummaryEntryForSlot(slotNumber);
    const bayDisplay = uiShared.displaySlotState(slot, smartEntry, slotOccupancy(slot), { fallbackLabel: slot?.health || slot?.state });
    const pathFaultText = ["critical", "warning"].includes(seed.pathState?.health_grade) ? seed.pathState.health_text : null;
    const hostNode = nodes.get("host") || {
      id: "host",
      kind: "host",
      label: fabric.system_label || fabric.system_id || "Host",
      metrics: {},
    };
    const mprDevice = branchMprDevice(seed, trace);
    const controller = branchControllerContext(seed, mprDevice, trace, fabric);
    const controllerName = controller.name;
    const stateName = seed.state || seed.pathState?.state || seed.pathNode?.status || mprDevice?.state || "unknown";
    const controllerId = controller.id;
    const controllerNode = controller.node;
    const pathId = seed.pathState?.path_id || seed.pathNode?.id || (controllerName && stateName ? `path:${controllerName}:${classToken(stateName)}` : null);
    const pathNode = controller.unread ? null : nodes.get(pathId) || seed.pathNode || (ownDirectPath(seed, trace) ? null : firstTraceNode(trace, fabric, (node) => (
      node?.kind === "path" && (!controllerId || node.controller_id === controllerId)
    )));
    const pathNodeId = pathNode?.id && nodes.has(pathNode.id) ? pathNode.id : "";
    const pathTraceId = !pathNodeId && pathId && traceById(pathId, fabric) ? pathId : "";
    // A named path without its own MPR row borrows no sibling port's expander
    // or controller enclosure; its port detail is not read.
    const portNotRead = !linuxSes && !storageFabric && branchPortNotRead(seed, mprDevice, trace);
    const portOwner = window.SasFabricTransport?.portOwner?.(fabric, seed.pathState, mprDevice);
    const traceExpanders = portOwner || portNotRead || ownDirectPath(seed, trace) ? [] : list(trace.node_ids).map((id) => nodes.get(id))
      .filter((node) => node?.kind === "expander" && (!controllerId || node.controller_id === controllerId));
    const expanderNode = portOwner ? portOwner.expander : (ownDirectPath(seed, trace) ? null : seed.expanderNode) || (traceExpanders.length === 1 ? traceExpanders[0] : null);
    const enclosureNode = nodes.get(mprDevice?.enclosure_id) || firstTraceNode(trace, fabric, (node) => (
      ["enclosure", "mpr-enclosure", "ses-enclosure", "storage-enclosure"].includes(node?.kind)
      && !(portNotRead && node.kind === "mpr-enclosure")
      && (!controllerId || !node.controller_id || node.controller_id === controllerId)
    ));
    const expanderPhy = expanderPhyForDevice(expanderNode, mprDevice);
    const transportPort = window.SasFabricTransport?.resolveTransportPort?.(fabric, seed.pathState);
    const sesNodes = list(trace.node_ids)
      .map((nodeId) => nodes.get(nodeId))
      .filter((node) => sesNodeTouchesSlot(node, slotNumber));
    const poolNode = firstTraceNode(trace, fabric, (node) => node?.kind === "pool");
    const vdevNode = firstTraceNode(trace, fabric, (node) => node?.kind === "vdev");
    const zone = backplaneZoneForSlot(slotNumber, fabric);
    const backplaneNode = zone.id ? nodes.get(zone.id) : null;
    const fullDeviceName = trace.metrics?.device_name || slot?.device_name || "";
    const compactDiskDevice = compactDeviceLabel(fullDeviceName, 40);
    const diskModel = slot?.model || trace.metrics?.model || seed.pathState?.model;
    const diskSerial = slot?.serial || trace.metrics?.serial || seed.pathState?.serial;
    const diskSize = slot?.size_human || trace.metrics?.size_human || seed.pathState?.size_human;
    const diskLun = slot?.logical_unit_id || trace.metrics?.logical_unit_id || seed.pathState?.logical_unit_id;
    const diskSasAddress = slot?.sas_address || trace.metrics?.sas_address || seed.pathState?.sas_address;
    const diskVdevClass = slot?.vdev_class || trace.metrics?.vdev_class || seed.pathState?.vdev_class;
    const diskBlockSizes = [
      slot?.logical_block_size || trace.metrics?.logical_block_size || seed.pathState?.logical_block_size,
      slot?.physical_block_size || trace.metrics?.physical_block_size || seed.pathState?.physical_block_size,
    ].filter(Boolean).join(" / ");
    const diskSmartDevices = list(slot?.smart_device_names || trace.metrics?.smart_device_names || seed.pathState?.smart_device_names).join(", ");
    const location = diskLocation(slotNumber, trace);
    const diskTitle = diskModel || compactDeviceLabel(fullDeviceName, 36) || location.label;
    const serialAlreadyShown = diskSerial && compactDiskDevice.includes(diskSerial);
    const diskSubtitle = [
      compactDiskDevice,
      serialAlreadyShown ? null : diskSerial,
      diskSize,
    ].filter(Boolean).join(" / ");
    const iocFacts = controllerNode?.raw?.iocfacts || {};
    const controllerDiagnostics = controllerNode?.metrics?.kernel_diagnostics || controllerNode?.raw?.kernel_diagnostics;
    const linkDiagnostics = mprDevice?.diagnostics;
    const poolTitle = displayLabel(poolNode) || slot?.pool_name || trace.metrics?.pool_name;
    const vdevTitle = displayLabel(vdevNode) || slot?.vdev_name || trace.metrics?.vdev_name;
    const sourceTitle = displayLabel(controllerNode) || controllerName || "not read";
    const pathTitle = displayLabel(pathNode) || seed.pathState?.ses_device || (ownDirectPath(seed, trace)
      ? `${controllerName || "controller not read"} ${seed.pathState?.state || "state not read"}` : controllerName || "not read");
    const pathContext = compactDeviceLabel(mprDevice?.member_device_name || seed.device_name || fullDeviceName, 42);
    const branchHeaderContext = [
      pathTitle && pathTitle !== sourceTitle ? pathTitle : null,
      pathContext,
    ].filter(Boolean).join(" / ");
    const cards = [
      renderDiskPathCard({
        kind: labels.host,
        title: displayLabel(hostNode) || "Host",
        subtitle: fabric.selected_enclosure_label || fabric.system_id || "",
        facts: [
          [location.kind, location.label],
          [linuxSes || storageFabric ? "Sources" : "Controllers", fabricCountText(fabric, "controllers", list(fabric.controllers).length)],
        ],
        hoverFacts: [
          ["System ID", fabric.system_id],
          ["Enclosure ID", fabric.selected_enclosure_id],
          ["Trace", trace.id],
        ],
        status: hostNode.status || "online",
        nodeId: hostNode.id,
      }),
      renderDiskPathCard({
        kind: labels.source,
        title: sourceTitle,
        subtitle: controllerNode?.raw?.board || controllerNode?.raw_id || "",
        facts: [
          [linuxSes ? "SES devices" : storageFabric ? "Source" : "PCIe slot", linuxSes ? controllerNode?.metrics?.ses_device_count : storageFabric ? controllerNode?.raw?.source : controllerNode?.metrics?.pcie_slot || controllerNode?.raw?.pcie_slot],
          ["FW", linuxSes || storageFabric ? null : controllerNode?.metrics?.firmware || controllerNode?.raw?.firmware],
          ["Temp", linuxSes || storageFabric ? null : controllerNode?.metrics?.temperature],
          ["PHY", linuxSes || storageFabric ? null : phyFact(controllerNode?.metrics?.linked_phy_count, controllerNode?.metrics?.phy_count, metricNotRead(controllerNode, "linked_phy_count"))],
          ["IOC", linuxSes || storageFabric ? null : iocFacts.iocstatus],
          ["Events", linuxSes || storageFabric ? null : diagnosticSummary(controllerDiagnostics)],
        ],
        hoverFacts: [
          ["Device", controllerNode?.raw?.device || controllerNode?.raw_id],
          ["PCI address", controllerNode?.metrics?.pci_address || controllerNode?.raw?.pci_address],
          ["PCI location", controllerNode?.raw?.pci_location],
          ["PCI parent", controllerNode?.raw?.pci_parent],
          ["ACPI handle", controllerNode?.raw?.acpi_handle],
          ["PCIe type", controllerNode?.raw?.pcie_slot_type],
          ["PCIe usage", controllerNode?.raw?.pcie_slot_usage],
          ["PCI device", controllerNode?.raw?.pci_device],
          ["PCI vendor", controllerNode?.raw?.pci_vendor],
          ["Chip", controllerNode?.raw?.chip],
          ["Path counts", formatCountMap(controllerNode?.metrics?.path_counts || controllerNode?.raw?.path_counts)],
          ["Kernel devices", list(controllerDiagnostics?.devices).join(", ")],
          ["Kernel targets", list(controllerDiagnostics?.targets).join(", ")],
          ["Kernel sense", diagnosticSenseSummary(controllerDiagnostics)],
          ["Kernel loginfo", diagnosticLoginfoSummary(controllerDiagnostics)],
          ["IOC log", iocFacts.iocloginfo],
          ["IOC exceptions", iocFacts.iocexceptions],
          ["Max targets", iocFacts.maxtargets],
          ["Max expanders", iocFacts.maxsasexpanders],
          ["Max enclosures", iocFacts.maxenclosures],
          ["Capabilities", iocFacts.ioccapabilities],
        ],
        status: controllerNode?.status || stateName,
        nodeId: controllerNode?.id || "",
      }),
      renderDiskPathCard({
        kind: labels.path,
        title: pathTitle,
        subtitle: compactDeviceLabel(seed.pathState?.ses_device || pathNode?.raw?.ses_device || mprDevice?.member_device_name || seed.device_name || displayLabel(pathNode) || "no per-disk path", 42),
        facts: [
          [linuxSes ? "SES device" : storageFabric ? "Path" : "Speed", linuxSes ? seed.pathState?.ses_device || pathNode?.raw?.ses_device : storageFabric ? pathNode?.raw?.path_type || pathNode?.raw?.source : portNotRead ? "not read" : formatLinkSpeed(mprDevice?.speed)],
          [linuxSes ? "Block SG" : "PHY", linuxSes ? seed.pathState?.sg_device : storageFabric ? null : expanderPhy?.phy],
          [linuxSes ? "HCTL" : "Remote", linuxSes ? seed.pathState?.scsi_hctl : storageFabric ? null : expanderPhy?.remote_phy],
          [linuxSes ? "Transport" : "Handle", linuxSes ? [seed.pathState?.transport_protocol, seed.pathState?.target_port_protocol].filter(Boolean).join(" / ") : storageFabric ? null : mprDevice?.handle],
          ["Parent", linuxSes || storageFabric ? null : mprDevice?.parent],
          ["HBA slot", linuxSes || storageFabric ? null : mprDevice?.mpr_slot],
          ["Events", linuxSes || storageFabric ? null : linkEventText(mprDevice, controllerDiagnostics)],
        ],
        hoverFacts: [
          ["Path state", stateName],
          ["Port PHYs", seed.pathState?.sas_transport_port_id || fabric.raw?.sas_transport_available === true ? (transportPort?.state === "read" ? transportPort.phys.map((phy) => phy.phy).join(", ") : "Not read") : null],
          ["Port PHY counters", transportPort?.state === "read" ? transportPort.phys.map(expanderPhyErrorText).filter(Boolean).join(" / ") : null],
          ["Member device", mprDevice?.member_device_name || seed.device_name],
          ["Disk identity", [seed.pathState?.model, seed.pathState?.serial, seed.pathState?.size_human].filter(Boolean).join(" / ")],
          ["SAS / LUN", seed.pathState?.sas_address || seed.pathState?.logical_unit_id],
          ["Attached SAS", seed.pathState?.attached_sas_address],
          ["PHY", seed.pathState?.phy_identifier],
          ["Block size", [seed.pathState?.logical_block_size, seed.pathState?.physical_block_size].filter(Boolean).join(" / ")],
          ["SMART device", list(seed.pathState?.smart_device_names).join(", ")],
          ["MPR device", mprDevice?.mpr_device || expanderPhy?.device],
          ["SAS address", mprDevice?.sas_address],
          ["Enclosure handle", mprDevice?.enclosure_handle],
          ["Kernel targets", list(linkDiagnostics?.targets).join(", ")],
          ["Kernel sense", diagnosticSenseSummary(linkDiagnostics)],
          ["Kernel loginfo", diagnosticLoginfoSummary(linkDiagnostics)],
          ["Recent kernel events", diagnosticRecentSummary(linkDiagnostics)],
          ["Min speed", formatLinkSpeed(expanderPhy?.min)],
          ["Max speed", formatLinkSpeed(expanderPhy?.max)],
          ["Expander device", expanderPhy?.device],
          ["PHY errors", linuxSes || storageFabric ? null : expanderPhyErrorText(expanderPhy)],
        ],
        status: stateName,
        nodeId: pathNodeId,
        traceId: pathNodeId ? "" : pathTraceId,
      }),
      renderDiskPathCard({
        kind: labels.enclosure,
        title: displayLabel(expanderNode) || displayLabel(enclosureNode) || sesNodes.map(displayLabel).filter(Boolean).join(" + ") || (linuxSes ? "SES enclosure" : storageFabric ? "Storage view"
          : fabricCountState(fabric, "expanders") === "not_read" ? "Expander not read" : "Expander not reported"),
        subtitle: [
          linuxSes ? seed.pathState?.ses_device || pathNode?.raw?.ses_device || enclosureNode?.raw_id : null,
          !linuxSes && !storageFabric && displayLabel(enclosureNode) && displayLabel(enclosureNode) !== displayLabel(expanderNode) ? `MPR ${displayLabel(enclosureNode)}` : null,
          sesNodes.map(displayLabel).join(" + "),
        ].filter(Boolean).join(" / "),
        facts: [
          ["Expander", portOwner?.text && !ownDirectPath(seed, trace) ? portOwner.text : null],
          [linuxSes ? "SG device" : storageFabric ? "Evidence" : "WWN", linuxSes ? enclosureNode?.raw_id || seed.pathState?.ses_device : storageFabric ? enclosureNode?.raw?.source : expanderNode?.raw_id || enclosureNode?.raw_id],
          ["PHY", linuxSes || storageFabric ? null : phyFact(expanderNode?.metrics?.linked_phys, expanderNode?.metrics?.num_phys, metricNotRead(expanderNode, "linked_phys"))],
          ["Enclosure", linuxSes ? enclosureNode?.raw?.enclosure_label : mprDevice?.enclosure_handle || enclosureNode?.raw?.enc_handle],
          ["Devices", linuxSes || storageFabric ? null : metricNotRead(expanderNode, "linked_phys") ? "not read" : formatCountMap(expanderNode?.raw?.device_counts)],
          ["PHY errors", linuxSes || storageFabric ? null : expanderNode?.metrics?.phy_error_counters],
        ],
        hoverFacts: [
          ["Dev handle", expanderNode?.raw?.dev_handle],
          ["Parent handle", expanderNode?.raw?.parent],
          ["Enc handle", expanderNode?.raw?.enc_handle || enclosureNode?.raw?.enc_handle],
          ["SAS level", expanderNode?.raw?.sas_level || expanderNode?.metrics?.sas_level],
          ["SES devices", sesNodes.map(displayLabel).join(" + ")],
          ["MPR enclosure type", enclosureNode?.raw?.type],
          ["Selected disk slots", formatSlots(expanderNode?.metrics?.selected_disk_slots, 999)],
        ],
        status: expanderNode?.status || enclosureNode?.status || stateName,
        nodeId: expanderNode?.id || enclosureNode?.id || "",
      }),
      renderDiskPathCard({
        kind: location.physical ? labels.backplane : "Location",
        title: location.physical ? displayLabel(backplaneNode) || zone.label : "Physical location unavailable",
        subtitle: location.physical ? zone.range : "Disk number is an inventory ordinal",
        facts: [
          ["Selected", location.label],
          ["SES element", slot?.ssh_ses_element_id],
          ["Enclosure", slot?.enclosure_name],
        ],
        hoverFacts: [
          ["Enclosure bays", location.physical ? formatSlots(zone.slots, 999) : null],
          ["SES targets", list(slot?.ssh_ses_targets).map((target) => `${target.ses_device}:${target.ses_element_id}`).join(", ")],
          ["SES device", slot?.ssh_ses_device],
          ["Mapping source", slot?.mapping_source],
          ["Raw status", slot?.raw_status?.status],
          ["Descriptor", slot?.raw_status?.descriptor],
        ],
        status: slot?.state || trace.status || "online",
        nodeId: location.physical ? backplaneNode?.id || zone.id || "" : "",
      }),
      poolTitle && (storageFabric || linuxSes) ? renderDiskPathCard({
        kind: labels.pool,
        title: poolTitle,
        subtitle: [
          pathNode?.raw?.pool_owner_label ? `owner ${pathNode.raw.pool_owner_label}` : null,
          pathNode?.raw?.fence_owner_label ? `fence ${pathNode.raw.fence_owner_label}` : null,
        ].filter(Boolean).join(" / "),
        facts: [
          ["Visible on", list(pathNode?.raw?.visible_on_labels).join(", ")],
          ["Slots", sortedSlots(poolNode?.slots).length || null],
        ],
        status: poolNode?.status || stateName,
        nodeId: poolNode?.id || "",
      }) : "",
      vdevTitle && (storageFabric || linuxSes) ? renderDiskPathCard({
        kind: labels.vdev,
        title: vdevTitle,
        subtitle: slot?.pool_name || trace.metrics?.pool_name || "",
        facts: [
          ["Slots", sortedSlots(vdevNode?.slots).length || null],
          ["State", vdevNode?.status],
        ],
        status: vdevNode?.status || stateName,
        nodeId: vdevNode?.id || "",
      }) : "",
      renderDiskPathCard({
        kind: labels.disk,
        title: diskTitle,
        subtitle: diskSubtitle,
        facts: [
          ["Pool / vdev", [slot?.pool_name, slot?.vdev_name].filter(Boolean).join(" / ")],
          ["Health", smartHealthFact(smartSummary, slot, smartEntry, pathFaultText)],
          ["SAS / LUN", mprDevice?.sas_address || diskSasAddress || diskLun],
          ["SMART", smartSummaryLine(smartSummary, smartEntry)],
          ["Member", mprDevice?.member_device_name || seed.device_name],
          ["Events", linkEventText(mprDevice, controllerDiagnostics)],
        ],
        hoverFacts: [
          ["Serial", diskSerial],
          ["Model", diskModel],
          ["Size", diskSize],
          ["Vdev class", diskVdevClass],
          ["Block size", diskBlockSizes],
          ["SMART device", diskSmartDevices],
          ["Kernel sense", diagnosticSenseSummary(linkDiagnostics)],
          ["Recent kernel events", diagnosticRecentSummary(linkDiagnostics)],
          ["GPTID", slot?.gptid],
          ["Multipath state", slot?.multipath?.state || slot?.multipath?.provider_state],
          ["SMART", smartSummaryLine(smartSummary, smartEntry)],
          ["Power on", formatSmartPowerOnFact(smartSummary)],
          ["Last SMART test", [slot?.last_smart_test_type, slot?.last_smart_test_status].filter(Boolean).join(" / ")],
          ["Transport", [slot?.transport_protocol, slot?.scsi_hctl, slot?.sg_device].filter(Boolean).join(" / ")],
          ["Attached SAS", slot?.attached_sas_address],
        ],
        status: bayDisplay.tone,
        traceId: trace.id,
      }),
    ];
    return `
      <section class="disk-path-branch status-${classToken(stateName)}">
        <div class="disk-path-branch-header">
          <span>${escapeHtml(sourceTitle)}</span>
          <strong>${escapeHtml(stateName)}</strong>
          <small>${escapeHtml(branchHeaderContext)}</small>
        </div>
        <div class="disk-path-flow">
          ${cards.filter(Boolean).map((card, index) => `${index ? '<span class="disk-path-arrow">-&gt;</span>' : ""}${card}`).join("")}
        </div>
      </section>
    `;
  }

  function renderDiskPathMode(fabric) {
    const trace = selectedDiskTrace(fabric);
    if (!trace) {
      return '<div class="warning-item muted compact">No disk path traces are available for this fabric payload.</div>';
    }
    const slotNumber = sortedSlots(trace.slots)[0];
    const slot = slotByNumber(slotNumber);
    const selectedModel = slot?.model || trace.metrics?.model;
    const selectedSerial = slot?.serial || trace.metrics?.serial;
    const selectedSize = slot?.size_human || trace.metrics?.size_human;
    const selectedPool = slot?.pool_name || trace.metrics?.pool_name;
    const selectedVdev = slot?.vdev_name || trace.metrics?.vdev_name;
    const selectedDevice = slot?.device_name || trace.metrics?.device_name;
    const branches = branchSeedsForDiskTrace(trace, fabric);
    const evidencePanels = branches
      .map((seed) => diskPathBranchEvidence(seed, trace, fabric))
      .filter(Boolean);
    return `
      <div class="disk-path-view">
        <div class="disk-path-picker">
          <div class="disk-path-selected">
            <span class="fabric-stage-title">Selected disk</span>
            <strong>${escapeHtml(diskLocation(slotNumber, trace).label)}</strong>
            <small>${escapeHtml([
              selectedModel,
              compactDeviceLabel(selectedDevice, 44),
              selectedSerial && !compactDeviceLabel(selectedDevice, 44).includes(selectedSerial) ? selectedSerial : null,
              selectedSize,
              selectedPool,
              selectedVdev,
            ].filter(Boolean).join(" / ") || "No disk metadata")}</small>
          </div>
          <div class="fabric-bay-grid disk-path-bay-grid is-layout">
            ${renderDiskPathBayPicker(fabric, slotNumber)}
          </div>
        </div>
        <div class="disk-path-board">
          ${branches.map((seed) => renderDiskPathBranch(seed, trace, fabric, slotNumber)).join("")}
        </div>
        ${evidencePanels.length ? `
          <div class="disk-path-evidence-stack">
            ${evidencePanels.join("")}
          </div>
        ` : ""}
      </div>
    `;
  }

  function renderTraceChainForTrace(trace, fabric) {
    const nodes = nodeMap(fabric);
    const links = linkMap(fabric);
    const chain = list(trace.node_ids).map((nodeId) => nodes.get(nodeId)).filter(Boolean);
    const linkRows = list(trace.link_ids).map((linkId) => links.get(linkId)).filter(Boolean);
    return `
      <div class="fabric-trace-grid">
        <div class="fabric-trace-chain">
          ${chain.map((node, index) => `
            <div class="fabric-trace-step">
              <span class="fabric-trace-index">${index + 1}</span>
              ${renderNodeButton(node, { extra: "trace-step-node" })}
            </div>
          `).join("")}
        </div>
        <div class="fabric-link-list">
          <h3>Connections in this trace</h3>
          ${linkRows.length ? linkRows.map((link) => `
            <button type="button" class="fabric-link-row status-${classToken(link.status)}" data-fabric-node="${escapeHtml(link.target)}">
              <span>${escapeHtml(formatKind(link.kind))}</span>
              <strong>${escapeHtml(link.source)} -> ${escapeHtml(link.target)}</strong>
              <small>${escapeHtml(formatSlots(link.related_slots || trace.slots, 64))}</small>
            </button>
          `).join("") : '<span class="fabric-empty-note">No link rows on this trace yet.</span>'}
        </div>
      </div>
    `;
  }

  function renderTraceBreadcrumbs(fabric) {
    const current = currentSelectionRef();
    const crumbs = state.selectionTrail.filter((ref) => selectionRefExists(ref, fabric));
    if (!current && !crumbs.length) {
      return "";
    }
    const crumbMarkup = crumbs.map((ref, index) => `
      <span class="fabric-trace-separator">/</span>
      <button type="button" class="fabric-trace-crumb" data-fabric-breadcrumb="${index}">
        ${escapeHtml(selectionRefLabel(ref, fabric))}
      </button>
    `).join("");
    const currentMarkup = current ? `
      <span class="fabric-trace-separator">/</span>
      <span class="fabric-trace-crumb current">${escapeHtml(selectionRefLabel(current, fabric))}</span>
    ` : "";
    return `
      <nav class="fabric-trace-breadcrumbs" aria-label="Physical trace breadcrumbs">
        <button type="button" class="fabric-trace-crumb" data-fabric-trace-home>Physical Trace</button>
        ${crumbMarkup}
        ${currentMarkup}
      </nav>
    `;
  }

  function renderTraceMode(fabric) {
    const trace = selectedTrace();
    const node = selectedNode();
    const breadcrumbs = renderTraceBreadcrumbs(fabric);
    if (trace) {
      return `${breadcrumbs}${renderTraceChainForTrace(trace, fabric)}`;
    }
    if (node) {
      const relatedTraces = relatedTracesForNode(node, fabric);
      return `
        ${breadcrumbs}
        <div class="fabric-trace-grid">
          <div class="fabric-trace-chain">
            <div class="fabric-trace-step">
              <span class="fabric-trace-index">1</span>
              ${renderNodeButton(node, { extra: "trace-step-node" })}
            </div>
          </div>
          <div class="fabric-link-list">
            <h3>Related Traces</h3>
            ${relatedTraces.length ? relatedTraces.slice(0, 24).map(renderTraceSummaryButton).join("") : '<span class="fabric-empty-note">No related traces reported.</span>'}
          </div>
        </div>
      `;
    }
    return '<div class="warning-item muted compact">Select a trace or fabric object to render the physical chain.</div>';
  }

  function renderTraceSummaryButton(trace) {
    const selected = state.selectedTraceId === trace.id;
    const visited = !selected && traceIsInSelectionTrail(trace.id);
    const slotText = formatSlots(trace.slots, 18);
    const trailText = selected ? `${slotText} (selected)` : visited ? `${slotText} (visited)` : slotText;
    return `
      <button type="button" class="fabric-trace-summary${selected ? " is-selected" : ""}${visited ? " is-visited" : ""}" data-fabric-trace="${escapeHtml(trace.id)}">
        <span>${escapeHtml(trace.kind === "bay" ? diskLocation(sortedSlots(trace.slots)[0], trace).kind : formatKind(trace.kind))}</span>
        <strong>${escapeHtml(displayLabel(trace) || trace.id)}</strong>
        <small>${escapeHtml(trailText)}</small>
      </button>
    `;
  }

  function renderBayPathMembers(pathStates) {
    return list(pathStates).length ? `
      <div class="fabric-path-member-list">
        ${list(pathStates).map((pathState) => {
          const stateName = pathState.state || "unknown";
          const deviceName = pathState.device_name || pathState.member_device_name || "";
          return `
            <div class="fabric-path-member-card status-${classToken(stateName)}">
              <div>
                <strong>${escapeHtml(pathState.controller_label || pathState.controller || pathState.path_id || "path")}</strong>
                <span>${escapeHtml(stateName)}</span>
              </div>
              ${deviceName ? `<small title="${escapeHtml(deviceName)}">${escapeHtml(compactDeviceLabel(deviceName, 54))}</small>` : ""}
              <dl>
                ${pathState.source ? `<div><dt>Source</dt><dd>${escapeHtml(pathState.source)}</dd></div>` : ""}
                ${pathState.path_type ? `<div><dt>Type</dt><dd>${escapeHtml(pathState.path_type)}</dd></div>` : ""}
                ${pathState.ses_device ? `<div><dt>SES</dt><dd>${escapeHtml(pathState.ses_device)}</dd></div>` : ""}
                ${pathState.sg_device ? `<div><dt>SG</dt><dd>${escapeHtml(pathState.sg_device)}</dd></div>` : ""}
                ${pathState.scsi_hctl ? `<div><dt>HCTL</dt><dd>${escapeHtml(pathState.scsi_hctl)}</dd></div>` : ""}
                ${pathState.transport_protocol ? `<div><dt>Transport</dt><dd>${escapeHtml([pathState.transport_protocol, pathState.target_port_protocol].filter(Boolean).join(" / "))}</dd></div>` : ""}
                ${pathState.logical_unit_id || pathState.sas_address ? `<div><dt>SAS/LUN</dt><dd>${escapeHtml(pathState.sas_address || pathState.logical_unit_id)}</dd></div>` : ""}
              </dl>
            </div>
          `;
        }).join("")}
      </div>
    ` : '<span class="fabric-empty-note">No path members reported.</span>';
  }

  function renderSelectedBayInspector(trace, fabric) {
    const nodes = nodeMap(fabric);
    const slotNumber = sortedSlots(trace.slots)[0];
    const slot = slotByNumber(slotNumber);
    const pathStates = list(trace.metrics?.path_states);
    const sourceNode = firstTraceNode(trace, fabric, (node) => node?.kind === "controller");
    const pathNode = firstTraceNode(trace, fabric, (node) => node?.kind === "path");
    const enclosureNode = firstTraceNode(trace, fabric, (node) => ["ses-enclosure", "mpr-enclosure", "storage-enclosure"].includes(node?.kind));
    const poolNode = firstTraceNode(trace, fabric, (node) => node?.kind === "pool");
    const vdevNode = firstTraceNode(trace, fabric, (node) => node?.kind === "vdev");
    const backplaneNode = firstTraceNode(trace, fabric, (node) => node?.kind === "backplane");
    const deviceName = trace.metrics?.device_name || slot?.device_name || "";
    const compactDevice = compactDeviceLabel(deviceName, 56);
    const stateName = slot?.health || slot?.state || pathStates[0]?.state || trace.status || "unknown";
    const location = diskLocation(slotNumber, trace);
    const bayLabel = location.label;
    const bayModel = slot?.model || trace.metrics?.model;
    const baySerial = slot?.serial || trace.metrics?.serial;
    const baySize = slot?.size_human || trace.metrics?.size_human;
    const bayLun = slot?.logical_unit_id || trace.metrics?.logical_unit_id;
    const bayBlockSizes = [
      slot?.logical_block_size || trace.metrics?.logical_block_size,
      slot?.physical_block_size || trace.metrics?.physical_block_size,
    ].filter(Boolean).join(" / ");
    const baySmartDevices = list(slot?.smart_device_names || trace.metrics?.smart_device_names).join(", ");
    const modelLine = [bayModel, baySize].filter(Boolean).join(" / ");
    const sourceLabel = displayLabel(sourceNode) || pathStates[0]?.controller_label || pathStates[0]?.controller || fabric.system_label || "source";
    const pathLabel = displayLabel(pathNode) || pathStates[0]?.ses_device || pathStates[0]?.path_id || pathStates[0]?.path_type;
    const smartSummary = smartSummaryForSlot(slotNumber);
    const smartEntry = smartSummaryEntryForSlot(slotNumber);
    const bayHero = uiShared.displaySlotState(slot, smartEntry, slotOccupancy(slot), { fallbackLabel: stateName });
    return `
      <div class="fabric-selected-bay">
        <section class="fabric-selected-bay-hero status-${classToken(bayHero.tone)}">
          <div>
            <span class="fabric-stage-title">Selected ${escapeHtml(location.kind)}</span>
            <strong>${escapeHtml(bayLabel)}</strong>
            <small>${escapeHtml(modelLine || compactDevice || "No disk metadata")}</small>
          </div>
          <span class="fabric-selected-bay-state">${escapeHtml(bayHero.label)}</span>
        </section>

        <div class="fabric-inspector-fact-grid">
          ${inspectorFact("Device", compactDevice || deviceName, { wide: true })}
          ${slot?.health && slot.health !== bayHero.label ? inspectorFact("Source health", slot.health) : ""}
          ${inspectorFact("Model", bayModel)}
          ${inspectorFact("Serial", baySerial)}
          ${inspectorFact("Size", baySize)}
          ${inspectorFact("Pool", displayLabel(poolNode) || trace.metrics?.pool_name || slot?.pool_name)}
          ${inspectorFact("Vdev", displayLabel(vdevNode) || trace.metrics?.vdev_name || slot?.vdev_name)}
          ${inspectorFact("Source", sourceLabel)}
          ${inspectorFact("Path", pathLabel)}
          ${inspectorFact("View", displayLabel(enclosureNode) || slot?.enclosure_name)}
          ${location.physical ? inspectorFact("Bay Group", displayLabel(backplaneNode)) : inspectorFact("Location", "Physical location unavailable")}
          ${inspectorFact("Fabric", trace.metrics?.fabric_kind)}
        </div>

        <section class="fabric-inspector-section">
          <h4>Device Identity</h4>
          <div class="fabric-identity-card">
            ${deviceName ? `<code title="${escapeHtml(deviceName)}">${escapeHtml(deviceName)}</code>` : '<span class="fabric-empty-note">No device path reported.</span>'}
            <div>
              ${baySerial ? `<span><em>Serial</em>${escapeHtml(baySerial)}</span>` : ""}
              ${bayModel ? `<span><em>Model</em>${escapeHtml(bayModel)}</span>` : ""}
              ${baySize ? `<span><em>Size</em>${escapeHtml(baySize)}</span>` : ""}
              ${bayLun ? `<span><em>LUN</em>${escapeHtml(bayLun)}</span>` : ""}
              ${bayBlockSizes ? `<span><em>Block size</em>${escapeHtml(bayBlockSizes)}</span>` : ""}
              ${baySmartDevices ? `<span><em>SMART device</em>${escapeHtml(baySmartDevices)}</span>` : ""}
              ${smartSummaryLine(smartSummary, smartEntry) ? `<span><em>SMART</em>${escapeHtml(smartSummaryLine(smartSummary, smartEntry))}</span>` : ""}
              ${slot?.transport_protocol ? `<span><em>Transport</em>${escapeHtml([slot.transport_protocol, slot.scsi_hctl].filter(Boolean).join(" / "))}</span>` : ""}
              ${slot?.sg_device ? `<span><em>SG device</em>${escapeHtml(slot.sg_device)}</span>` : ""}
              ${slot?.attached_sas_address ? `<span><em>Attached SAS</em>${escapeHtml(slot.attached_sas_address)}</span>` : ""}
            </div>
          </div>
        </section>

        <section class="fabric-inspector-section">
          <h4>Selected Disk SMART</h4>
          ${renderSmartSummaryCard(slotNumber, slot)}
        </section>

        <section class="fabric-inspector-section">
          <h4>Where this comes from</h4>
          <div class="fabric-evidence-chip-list">${evidenceChips(trace.evidence)}</div>
        </section>

        <section class="fabric-inspector-section">
          <h4>Path Members</h4>
          ${renderBayPathMembers(pathStates)}
        </section>

        <section class="fabric-inspector-section">
          <h4>Friendly Label</h4>
          <div class="kv-grid">
            ${renderAliasRow(location.kind, { objectId: trace.id, objectKind: trace.kind, item: trace })}
          </div>
        </section>

        <section class="fabric-inspector-section">
          <h4>Items in this trace</h4>
          <div class="fabric-node-grid fabric-inspector-node-grid">${renderNodeGrid(list(trace.node_ids).map((nodeId) => nodes.get(nodeId)).filter(Boolean), 18)}</div>
        </section>
      </div>
    `;
  }

  function aliasScopeLabel(kind) {
    const kindName = String(kind || "").toLowerCase();
    if (["bay", "enclosure", "backplane", "ses-enclosure", "mpr-enclosure", "storage-enclosure", "expander"].includes(kindName)) {
      return "Enclosure";
    }
    return "System";
  }

  function renderAliasRow(label, { objectId, objectKind, item }) {
    if (state.offline) return kvRow(label, item?.display_label || item?.label || "Not set");
    if (!objectId) {
      return kvRow(label, "n/a");
    }
    const alias = aliasForObject(objectId);
    const savedLabel = alias?.label || "";
    const fallbackLabel = rawLabel(item) || objectId;
    const currentLabel = displayLabel(item) || fallbackLabel;
    const rawHint = currentLabel !== fallbackLabel ? `<small>Raw: ${escapeHtml(fallbackLabel)}</small>` : "";
    const writeAttributes = fabricAliasWriteAttributes();
    const writeTitle = fabricWritePolicyAllowsWrites()
      ? ""
      : ` title="${escapeHtml(fabricWritePolicyReason())}"`;
    const clearAttributes = savedLabel ? writeAttributes : (writeAttributes || " disabled");
    if (state.aliasEditObjectId === objectId) {
      const draftLabel = typeof state.aliasDraft === "string" ? state.aliasDraft : savedLabel;
      return `
        <form class="kv-row fabric-alias-row is-editing" data-fabric-alias-form>
          <span>${escapeHtml(label)}</span>
          <div class="fabric-alias-editor">
            <input
              type="text"
              value="${escapeHtml(draftLabel)}"
              placeholder="${escapeHtml(fallbackLabel)}"
              maxlength="80"
              autocomplete="off"
              aria-label="Friendly name for ${escapeHtml(fallbackLabel)}"
              data-fabric-alias-input
              data-fabric-alias-object="${escapeHtml(objectId)}"
              data-fabric-alias-kind="${escapeHtml(objectKind || "")}"
              data-fabric-alias-scope="auto"
              ${writeAttributes}${writeTitle}
            >
            <div class="fabric-alias-actions">
              <button type="submit"${writeAttributes}${writeTitle}>Save</button>
              <button type="button" data-fabric-alias-clear${clearAttributes}${writeTitle}>Clear</button>
              <button type="button" data-fabric-alias-cancel>Cancel</button>
            </div>
            <small>${escapeHtml(aliasScopeLabel(objectKind))} name / raw: ${escapeHtml(fallbackLabel)}</small>
          </div>
        </form>
      `;
    }
    return `
      <div class="kv-row fabric-alias-row">
        <span>${escapeHtml(label)}</span>
        <strong class="fabric-alias-display">
          <span class="fabric-alias-value">${escapeHtml(currentLabel)}</span>
          ${rawHint}
        </strong>
        <button
          type="button"
          class="fabric-alias-edit-button"
          title="${escapeHtml(fabricWritePolicyAllowsWrites() ? "Edit friendly name" : fabricWritePolicyReason())}"
          aria-label="Edit friendly name for ${escapeHtml(fallbackLabel)}"
          data-fabric-alias-edit="${escapeHtml(objectId)}"
          ${writeAttributes}
        >&#9998;</button>
      </div>
    `;
  }

  function openAliasEditor(objectId) {
    state.aliasEditGeneration += 1;
    state.aliasEditObjectId = objectId || null;
    state.aliasDraft = null;
  }

  function closeAliasEditor() {
    state.aliasEditGeneration += 1;
    state.aliasEditObjectId = null;
    state.aliasDraft = null;
  }

  function cancelAliasEdit() {
    closeAliasEditor();
    render();
  }

  async function saveAliasFromForm(form, { clear = false } = {}) {
    if (!fabricScopeIsCurrent()) {
      return;
    }
    if (fabricWriteBlockedByPolicy()) {
      render();
      return;
    }
    const input = form.querySelector("[data-fabric-alias-input]");
    if (!(input instanceof HTMLInputElement)) {
      return;
    }
    const objectId = input.dataset.fabricAliasObject || "";
    if (!objectId || objectId !== state.aliasEditObjectId) {
      return;
    }
    // Capture both URLs before awaiting. Navigation, refresh, or a newer draft
    // retires this operation, including its error and follow-up readback.
    const postUrl = scopedUrl("/api/sas-fabric/aliases");
    const readbackUrl = scopedUrl("/api/sas-fabric");
    const navigationGeneration = state.refreshRequestToken;
    const editorGeneration = ++state.aliasEditGeneration;
    const ownsCompletion = () => navigationGeneration === state.refreshRequestToken
      && editorGeneration === state.aliasEditGeneration
      && objectId === state.aliasEditObjectId && fabricScopeIsCurrent();
    const payload = {
      object_id: objectId,
      object_kind: input.dataset.fabricAliasKind || null,
      scope: input.dataset.fabricAliasScope || "auto",
      label: clear ? "" : input.value.trim(),
    };
    form.classList.add("is-saving");
    try {
      await fetchJson(postUrl, {
        method: "POST",
        readUiAuth: true,
        body: JSON.stringify(payload),
      });
      if (!ownsCompletion()) return;
      const fabric = await fetchJson(readbackUrl);
      if (!ownsCompletion()) return;
      closeAliasEditor();
      applyFabric(fabric, state.snapshot);
      render();
    } catch (error) {
      if (!ownsCompletion()) return;
      if (!handleFabricWriteRejection(error)) {
        state.error = error.message || String(error);
      }
      render();
    } finally {
      form.classList.remove("is-saving");
    }
  }

  function renderInspector(fabric, pageOnly = false) {
    const trace = selectedTrace();
    const node = selectedNode();
    if (!fabric) {
      elements.inspectorTitle.textContent = "Fabric Inspector";
      elements.inspectorBody.innerHTML = "No fabric data loaded.";
      return;
    }
    const topologyDetail = !pageOnly && state.mode === "topology" ? window.SasFabricTopology?.inspectorDetail() : null;
    if (topologyDetail) {
      window.SasFabricTopology.composeInspector(topologyDetail, { nodes: nodeMap(fabric), renderAliasRow,
        renderPage: () => renderInspector(fabric, true), title: elements.inspectorTitle, body: elements.inspectorBody });
      return;
    }
    if (trace) {
      const nodes = nodeMap(fabric);
      const pathStates = list(trace.metrics?.path_states);
      if (trace.kind === "bay") {
        const slotNumber = sortedSlots(trace.slots)[0];
        elements.inspectorTitle.textContent = `Selected ${diskLocation(slotNumber, trace).label}`;
        elements.inspectorBody.innerHTML = renderSelectedBayInspector(trace, fabric);
        return;
      }
      elements.inspectorTitle.textContent = `Selected ${formatKind(trace.kind)}`;
      elements.inspectorBody.innerHTML = `
        <div class="kv-grid">
          ${renderAliasRow("Trace", { objectId: trace.id, objectKind: trace.kind, item: trace })}
          ${kvRow("Type", formatKind(trace.kind))}
          ${kvRow("Slots", formatSlots(trace.slots, 999))}
          ${metricRows(trace.metrics, { state: "State", count: "Affected bays", device_name: "Device", pool_name: "Pool", vdev_name: "Vdev" })}
          ${kvRow("Sources", trace.evidence)}
        </div>
        ${pathStates.length ? `
          <section class="fabric-inspector-section">
            <h4>Path Members</h4>
            <div class="fabric-state-list">
              ${pathStates.map((pathState) => `
                <div class="fabric-state-row status-${classToken(pathState.state)}">
                  <span>${escapeHtml(pathState.controller_label || pathState.controller || "path")}</span>
                  <strong>${escapeHtml(pathState.state || "unknown")}</strong>
                  <small>${escapeHtml(pathState.device_name || "")}</small>
                </div>
              `).join("")}
            </div>
          </section>
        ` : ""}
        <section class="fabric-inspector-section">
          <h4>Items in this trace</h4>
          <div class="fabric-node-grid">${renderNodeGrid(list(trace.node_ids).map((nodeId) => nodes.get(nodeId)).filter(Boolean), 18)}</div>
        </section>
      `;
      return;
    }
    if (node) {
      const relatedTraces = relatedTracesForNode(node, fabric);
      const kindLabel = node.kind === "bay" ? diskLocation(sortedSlots(node.related_slots)[0], node).kind : formatKind(node.kind);
      elements.inspectorTitle.textContent = `Selected ${kindLabel}`;
      elements.inspectorBody.innerHTML = `
        <div class="kv-grid">
          ${renderAliasRow("Object", { objectId: node.id, objectKind: node.kind, item: node })}
          ${kvRow("Type", kindLabel)}
          ${kvRow("Status", node.status || "n/a")}
          ${kvRow("Raw ID", node.raw_id || "n/a")}
          ${kvRow("Slots", formatSlots(node.related_slots, 999))}
          ${metricRows(node.metrics, { present: "Present", health: "Health", device_name: "Device", pool_name: "Pool", vdev_name: "Vdev", pcie_slot: "PCIe slot", pci_address: "PCI address", linked_phys: "Linked PHYs", num_phys: "PHYs", path_counts: "Path counts", phy_error_counters: "PHY error counters" })}
          ${kvRow("Sources", node.evidence)}
        </div>
        <section class="fabric-inspector-section">
          <h4>Related Traces</h4>
          <div class="fabric-link-list">${relatedTraces.length ? relatedTraces.slice(0, 16).map(renderTraceSummaryButton).join("") : '<span class="fabric-empty-note">No trace rows reported.</span>'}</div>
        </section>
      `;
      return;
    }
    elements.inspectorTitle.textContent = "Fabric Inspector";
    elements.inspectorBody.innerHTML = "Select a controller, path, expander, enclosure, or bay trace.";
  }

  // A name too long for the select ends in an ellipsis; the title keeps the
  // full selected name readable on hover.
  function syncSelectTitle(select) {
    if (!select) {
      return;
    }
    const selectedOption = select.options?.[select.selectedIndex];
    select.title = (selectedOption?.textContent || "").trim();
  }

  // The header grid gives each select card the room its SELECTED label needs
  // when the row has it and shares any shortfall (style.css). A select's own
  // intrinsic width follows its longest option, so the room is measured from a
  // hidden copy that holds only the selected label: the browser's own font,
  // padding and arrow. A measurement is reused while the label is unchanged.
  const selectCardRoomCache = new WeakMap();

  function selectCardRoom(select) {
    const card = select?.closest?.(".meta-card");
    const label = (select?.options?.[select.selectedIndex]?.textContent || "").trim();
    if (!card || !label) {
      return null;
    }
    const cached = selectCardRoomCache.get(select);
    if (cached && cached.label === label) {
      return cached.room;
    }
    const probe = document.createElement("select");
    probe.className = select.className;
    probe.tabIndex = -1;
    probe.setAttribute("aria-hidden", "true");
    probe.style.cssText = "position: absolute; left: 0; top: 0; visibility: hidden; width: auto; min-width: 0; max-width: none;";
    const option = document.createElement("option");
    option.textContent = label;
    probe.append(option);
    card.append(probe);
    const selectWidth = probe.getBoundingClientRect().width;
    probe.remove();
    if (!(selectWidth > 0)) {
      return null;
    }
    const style = getComputedStyle(card);
    const chrome = ["paddingLeft", "paddingRight", "borderLeftWidth", "borderRightWidth"]
      .reduce((sum, key) => sum + (Number.parseFloat(style[key]) || 0), 0);
    const room = Math.ceil(selectWidth + chrome);
    selectCardRoomCache.set(select, { label, room });
    return room;
  }

  function syncHeaderSelectRoom() {
    const row = elements.systemSelect?.closest?.(".topbar-meta");
    if (!row) {
      return;
    }
    [
      [elements.systemSelect, "--fabric-system-card-room"],
      [elements.enclosureSelect, "--fabric-enclosure-card-room"],
    ].forEach(([select, property]) => {
      const room = selectCardRoom(select);
      if (room) {
        row.style.setProperty(property, `${room}px`);
      } else {
        row.style.removeProperty(property);
      }
    });
  }

  function renderSelectors() {
    const options = (items, current) => list(items).map(({ id, label }) => {
      const selected = id === current ? " selected" : "";
      return `<option value="${escapeHtml(id)}"${selected}>${escapeHtml(label || id)}</option>`;
    }).join("");
    const systemOptions = options(state.snapshot.systems, state.selectedSystemId);
    setSelectOptionsIfChanged(elements.systemSelect, systemOptions);
    elements.systemSelect.value = state.selectedSystemId || "";
    syncSelectTitle(elements.systemSelect);

    const enclosureOptions = options(state.snapshot.enclosures, state.selectedEnclosureId)
      || '<option value="">No enclosures found</option>';
    setSelectOptionsIfChanged(elements.enclosureSelect, enclosureOptions);
    elements.enclosureSelect.value = state.selectedEnclosureId || "";
    syncSelectTitle(elements.enclosureSelect);
    syncHeaderSelectRoom();
  }

  function renderSummary() {
    const fabric = state.fabric || {};
    const copy = fabricViewCopy(fabric);
    setSummaryCardText(elements.summaryControllers, ...copy.summary.controllers);
    setSummaryCardText(elements.summaryPaths, ...copy.summary.paths);
    setSummaryCardText(elements.summaryExpanders, ...copy.summary.expanders);
    setSummaryCardText(elements.summaryEnclosures, ...copy.summary.enclosures);
    elements.summaryControllers.textContent = fabricCountText(fabric, "controllers", list(fabric.controllers).length);
    elements.summaryPaths.textContent = fabricCountText(fabric, "paths", list(fabric.paths).length);
    elements.summaryExpanders.textContent = fabricCountText(fabric, "expanders", list(fabric.expanders).length);
    elements.summaryEnclosures.textContent = fabricCountText(fabric, "enclosures", list(fabric.enclosures).length);
    elements.summaryTraces.textContent = String(list(fabric.traces).length);
    elements.summaryLinks.textContent = String(list(fabric.links).length);
    elements.lastUpdated.textContent = formatTimestamp(state.snapshot.last_updated || fabric.generated_at);
  }

  function fabricRefreshingWindowSeconds(refreshIntervalSeconds) {
    const interval = Number(refreshIntervalSeconds);
    const scaled = Number.isFinite(interval) && interval > 0 ? interval * FABRIC_REFRESHING_WINDOW_INTERVALS : 0;
    return Math.min(FABRIC_REFRESHING_WINDOW_MAX_SECONDS, Math.max(FABRIC_REFRESHING_WINDOW_MIN_SECONDS, scaled));
  }

  // Age in seconds of the evidence read at `lastUpdated`, or null when it
  // cannot be trusted (missing, unparseable, or too far in the future).
  function fabricEvidenceAgeSeconds(lastUpdated, now) {
    if (!lastUpdated || !Number.isFinite(now)) {
      return null;
    }
    const readAt = new Date(lastUpdated).getTime();
    if (!Number.isFinite(readAt)) {
      return null;
    }
    const ageSeconds = (now - readAt) / 1000;
    if (ageSeconds < -FABRIC_EVIDENCE_CLOCK_SKEW_SECONDS) {
      return null;
    }
    return Math.max(0, ageSeconds);
  }

  function formatEvidenceAge(ageSeconds) {
    if (ageSeconds < 60) {
      return "less than a minute ago";
    }
    if (ageSeconds < 3600) {
      return `${Math.floor(ageSeconds / 60)} min ago`;
    }
    if (ageSeconds < 86400) {
      return `${Math.floor(ageSeconds / 3600)} h ago`;
    }
    return `${Math.floor(ageSeconds / 86400)} d ago`;
  }

  function fabricEvidenceContext() {
    return {
      lastUpdated: state.snapshot?.last_updated || null,
      refreshIntervalSeconds: state.snapshot?.refresh_interval_seconds,
      now: Date.now(),
    };
  }

  function fabricHasStaleHit(fabric) {
    return fabric?.snapshot_cache_state === "stale-hit" || fabric?.source_cache_state === "stale-hit";
  }

  function fabricTrustStatus(fabric, statusBase, evidence = {}) {
    const traceCount = Array.isArray(fabric?.traces) ? fabric.traces.length : 0;
    const traceLabel = `${traceCount} ${traceCount === 1 ? "trace" : "traces"}`;
    const selectionLabel = fabric?.selected_enclosure_label || fabric?.system_label || "current selection";
    const snapshotCacheState = String(fabric?.snapshot_cache_state || "miss");
    const sourceCacheState = String(fabric?.source_cache_state || "miss");
    const cacheStates = [snapshotCacheState, sourceCacheState];
    const staleHit = cacheStates.includes("stale-hit");
    const trustedFallback = cacheStates.includes("trusted-fallback");
    const ageSeconds = fabricEvidenceAgeSeconds(evidence?.lastUpdated, evidence?.now);
    // A stale-hit is a normal revalidation only while its evidence is young
    // and its age is known; anything else fails toward the STALE tone.
    const windowSeconds = fabricRefreshingWindowSeconds(evidence?.refreshIntervalSeconds);
    const revalidating = staleHit && !trustedFallback && ageSeconds !== null && ageSeconds <= windowSeconds;
    const retainedReasons = [];
    if (trustedFallback || (staleHit && !revalidating)) {
      if (snapshotCacheState === "trusted-fallback") {
        retainedReasons.push("last trusted inventory topology");
      } else if (snapshotCacheState === "stale-hit") {
        retainedReasons.push("stale inventory snapshot");
      }
      if (sourceCacheState === "trusted-fallback" || sourceCacheState === "stale-hit") {
        retainedReasons.push("stale source evidence");
      }
    }
    if (retainedReasons.length) {
      const ageNote = ageSeconds === null ? "of unknown age" : `read ${formatEvidenceAge(ageSeconds)}`;
      return {
        chipTone: "partial",
        suffix: "STALE",
        statusTone: "error",
        message: `Showing retained ${statusBase.toLowerCase()} evidence from ${retainedReasons.join(" and ")}, ${ageNote}. Loaded ${traceLabel} for ${selectionLabel}.`,
      };
    }

    const refreshNote = revalidating
      ? ` Evidence read ${formatEvidenceAge(ageSeconds)}; a background refresh was requested.`
      : "";
    const failedSources = Object.entries(fabric?.sources || {})
      .filter(([, source]) => source?.enabled && source.ok === false)
      .map(([name]) => String(name).toUpperCase());
    const actionableWarnings = (Array.isArray(fabric?.warnings) ? fabric.warnings : [])
      .filter((warning) => !isSasFabricEnrichmentWarning(warning));
    // A count the producer marks as not read whole, or does not say was read
    // whole, never leaves the page OK.
    const unreadCounts = fabricCountsIncomplete(fabric);
    const unvouchedCounts = fabricCountsUnvouched(fabric);
    if (failedSources.length || actionableWarnings.length || unvouchedCounts) {
      const details = [];
      if (failedSources.length) {
        details.push(`Failed sources: ${failedSources.join(", ")}.`);
      }
      if (actionableWarnings.length) {
        details.push(String(actionableWarnings[0]));
      } else if (unreadCounts) {
        details.push("Some controller data was not read.");
      } else if (unvouchedCounts) {
        details.push("Completeness of some controller data was not reported.");
      }
      return {
        chipTone: "partial",
        suffix: "PARTIAL",
        statusTone: "error",
        message: `Loaded ${traceLabel} for ${selectionLabel} with partial evidence. ${details.join(" ")}${refreshNote}`,
      };
    }

    return {
      chipTone: "ok",
      suffix: "DATA LOADED",
      statusTone: "info",
      refreshing: revalidating,
      // Seconds until this young evidence leaves the window and must be
      // re-evaluated (#1158), or null when nothing ages out.
      // Use the absolute timestamp, not the age clamped for display: tolerated
      // future clock skew must not cause an early check and a second timer.
      refreshingForSeconds: revalidating
        ? windowSeconds - (evidence.now - new Date(evidence.lastUpdated).getTime()) / 1000
        : null,
      message: `Loaded ${traceLabel} for ${selectionLabel}.${refreshNote}`,
    };
  }

  function cancelStaleAgeCheck() {
    if (state.staleAgeTimer !== null) {
      window.clearTimeout(state.staleAgeTimer);
      state.staleAgeTimer = null;
    }
  }

  // Young stale-hit evidence shows OK only while it is inside the refreshing
  // window. Re-evaluate the status locally (no request) when it ages out, so
  // an idle page cannot keep green OK on evidence that has become old.
  function scheduleStaleAgeCheck(refreshingForSeconds) {
    cancelStaleAgeCheck();
    if (state.pageHidden || !Number.isFinite(refreshingForSeconds)) {
      return;
    }
    state.staleAgeTimer = window.setTimeout(() => {
      state.staleAgeTimer = null;
      renderStatus();
    }, Math.max(0, Math.ceil(refreshingForSeconds * 1000)) + 1);
  }

  function renderStatus() {
    cancelStaleAgeCheck();
    const fabric = state.fabric;
    const copy = fabricViewCopy(fabric);
    let className = "status-chip";
    let text = copy.statusBase;
    if (state.offline) {
      text = "Saved map";
      elements.statusText.textContent = "This offline copy shows a saved connection map. It cannot refresh.";
      elements.statusText.dataset.tone = "info";
    } else if (state.loadError || state.error) {
      className += " error";
      text = `${copy.statusBase} ERR`;
      elements.statusText.textContent = state.loadError || state.error;
      elements.statusText.dataset.tone = "error";
    } else if (state.loading) {
      className += " partial";
      text = `${copy.statusBase} LOADING`;
      elements.statusText.textContent = state.retryMessage || `Loading ${copy.statusBase.toLowerCase()} data.`;
      elements.statusText.dataset.tone = "info";
    } else if (fabric?.available === false) {
      className += " partial";
      text = `${copy.statusBase} OFF`;
      elements.statusText.textContent = list(fabric.warnings)[0] || "Storage Fabric is not available for this system.";
      elements.statusText.dataset.tone = "error";
    } else if (fabric) {
      const trustStatus = fabricTrustStatus(fabric, copy.statusBase, fabricEvidenceContext());
      className += ` ${trustStatus.chipTone}`;
      text = `${copy.statusBase} ${trustStatus.suffix}`;
      elements.statusText.textContent = trustStatus.message;
      elements.statusText.dataset.tone = trustStatus.statusTone;
      if (trustStatus.refreshing) {
        scheduleStaleAgeCheck(trustStatus.refreshingForSeconds);
      }
    } else {
      elements.statusText.textContent = "Ready.";
      elements.statusText.dataset.tone = "info";
    }
    // Loaded or saved data is not healthy storage: a critical Topology check says so on every tab.
    const settled = state.offline || !(state.loadError || state.error || state.loading);
    const critical = settled && window.SasFabricTopology?.criticalNote?.(fabric, state.snapshot);
    if (critical) {
      [className, text] = ["status-chip error", text + critical.chip];
      elements.statusText.textContent += critical.text;
      elements.statusText.dataset.tone = "error";
    }
    if (state.loading && fabric) {
      const system = elements.systemSelect.title || fabric.system_label || "the previous system";
      const shelf = state.selectedEnclosureId && elements.enclosureSelect.title;
      elements.statusText.textContent += ` Still showing ${[system, shelf].filter(Boolean).join(" / ")}.`;
    }
    elements.apiChip.className = className;
    elements.apiChip.textContent = text;
  }

  function renderWarnings() {
    const warnings = list(state.fabric?.warnings);
    elements.warningList.innerHTML = warnings.length
      ? warnings.map((warning) => {
        const tone = isSasFabricEnrichmentWarning(warning) && state.fabric?.available !== false
          ? "muted compact"
          : "compact";
        return `<div class="warning-item ${tone}">${escapeHtml(warning)}</div>`;
      }).join("")
      : "";
  }

  function isSasFabricEnrichmentWarning(warning) {
    const text = String(warning || "").toLowerCase();
    return text.includes("sas fabric enrichment probes")
      || text.includes("storage fabric enrichment probes")
      || text.includes("fabric map is built from linux ses slot evidence")
      || text.includes("storage fabric is built from")
      || text.includes("storage fabric map is built from");
  }

  function focusButton({ label, title, meta, ref, mode, tone = "" }) {
    if (!ref?.id) {
      return "";
    }
    const selected = selectionRefEquals(ref, currentSelectionRef());
    const refAttr = ref.kind === "node"
      ? `data-fabric-node="${escapeHtml(ref.id)}"`
      : `data-fabric-trace="${escapeHtml(ref.id)}"`;
    return `
      <button
        type="button"
        class="fabric-focus-card${selected ? " is-selected" : ""}${tone ? ` tone-${classToken(tone)}` : ""}"
        data-fabric-mode-target="${escapeHtml(mode || state.mode)}"
        ${refAttr}
        title="${escapeHtml([title || ref.id, meta].filter(Boolean).join("\n"))}"
      >
        <span>${escapeHtml(label)}</span>
        <strong>${escapeHtml(title || ref.id)}</strong>
        <small>${escapeHtml(meta || "")}</small>
      </button>
    `;
  }

  function renderFocusStrip(fabric) {
    if (!elements.focusStrip || !fabric || fabric.available === false) {
      if (elements.focusStrip) {
        elements.focusStrip.innerHTML = "";
      }
      return;
    }
    const diagnosticNode = bestDiagnosticNode(fabric);
    const diagnostics = kernelDiagnostics(diagnosticNode);
    const defaultPathId = defaultTraceId(fabric);
    const defaultPath = traceById(defaultPathId, fabric);
    const defaultPathRecord = list(fabric.paths).find((path) => path.id === defaultPathId);
    // An open bay is the one the shortcut names; else the default bay.
    const bayOpen = state.mode === "disk" || [selectedTrace()?.kind, selectedNode()?.kind].includes("bay");
    const diskTrace = bayOpen ? selectedDiskTrace(fabric) : traceById(defaultDiskTraceId(fabric), fabric);
    const diskSlot = sortedSlots(diskTrace?.slots)[0];
    const diskSlotRecord = Number.isInteger(diskSlot) ? slotByNumber(diskSlot) : null;
    const items = [
      diagnosticNode ? focusButton({
        label: "Fault focus",
        title: displayLabel(diagnosticNode) || diagnosticNode.id,
        meta: diagnosticSummary(diagnostics) || (diagnostics?.error_count === 0 ? "Kernel messages to check" : "Most kernel errors"),
        ref: { kind: "node", id: diagnosticNode.id },
        mode: "trace",
        tone: diagnostics?.error_count === 0 ? "warning" : "error",
      }) : "",
      defaultPath ? focusButton({
        label: "Path focus",
        title: displayLabel(defaultPath) || defaultPath.label || defaultPath.id,
        meta: [
          defaultPathRecord?.state || defaultPath.metrics?.state,
          `${sortedSlots(defaultPath.slots).length} bay${sortedSlots(defaultPath.slots).length === 1 ? "" : "s"}`,
        ].filter(Boolean).join(" / "),
        ref: { kind: "trace", id: defaultPath.id },
        mode: "impact",
        tone: defaultPathRecord?.state || defaultPath.metrics?.state || defaultPath.status,
      }) : "",
      diskTrace ? focusButton({
        label: "Disk path",
        title: diskLocation(diskSlot, diskTrace).label,
        meta: [diskSlotRecord?.device_name || diskTrace.metrics?.device_name, diskSlotRecord?.vdev_name || diskTrace.metrics?.vdev_name].filter(Boolean).join(" / ") || "Open disk path",
        ref: { kind: "trace", id: diskTrace.id },
        mode: "disk",
        tone: "info",
      }) : "",
    ].filter(Boolean);
    elements.focusStrip.innerHTML = items.length
      ? `<div class="fabric-focus-grid">${items.join("")}</div>`
      : "";
  }

  function containerHidden() { return Boolean(elements.mapPanel?.closest?.("[hidden]")); }

  function renderModeChrome() {
    const copy = fabricViewCopy(state.fabric);
    const modeDetails = state.mode === "topology" ? topologyModeCopy : copy.modes[state.mode] || copy.modes.lanes;
    if (elements.pageEyebrow) {
      elements.pageEyebrow.textContent = copy.eyebrow;
    }
    if (elements.pageSummary) {
      elements.pageSummary.textContent = copy.pageSummary;
    }
    if (elements.refreshButton) {
      elements.refreshButton.textContent = copy.refresh;
    }
    elements.mapTitle.textContent = modeDetails.title;
    elements.mapSubtitle.textContent = modeDetails.subtitle;
    elements.modeButtons.forEach((button) => {
      const active = button.dataset.fabricMode === state.mode;
      const label = copy.modeLabels[button.dataset.fabricMode];
      if (label) {
        button.textContent = label;
      }
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", active ? "true" : "false");
    });
    if (elements.topologySearchRow) {
      elements.topologySearchRow.hidden = state.mode !== "topology";
    }
    // The Path Focus and Disk Path strip describes a selection Topology does not draw.
    if (elements.focusStrip) {
      elements.focusStrip.hidden = state.mode === "topology";
    }
    // Only visible Topology widens the page to the full window (sas_fabric_topology.css).
    document.body?.classList?.toggle("fabric-topology-mode", state.mode === "topology" && !containerHidden());
  }

  // pageScroll: the page's scroll position render keeps, for Topology to put
  // back before it aims an expanded or collapsed shelf's control.
  function renderMap(pageScroll = null) {
    const fabric = state.fabric;
    state.diagnosticPayloads = {};
    // Leaving Topology clears its pin, trace and search, with or without a payload.
    if (state.mode !== "topology") {
      window.SasFabricTopology?.release();
    }
    if (!fabric) {
      elements.mapPanel.innerHTML = '<div class="warning-item muted compact">No Storage Fabric payload has been loaded yet.</div>';
      renderFocusStrip(null);
      renderInspector(null);
      return;
    }
    if (fabric.available === false) {
      // Nothing is drawn for this scope, so a pin from the scope before it must not stay.
      window.SasFabricTopology?.release();
      const copy = fabricViewCopy(fabric);
      elements.mapPanel.innerHTML = `<div class="warning-item muted compact">${escapeHtml(copy.unavailableMap)}</div>`;
      renderFocusStrip(fabric);
      renderInspector(fabric);
      return;
    }
    if (state.selectedNodeId && !nodeById(state.selectedNodeId, fabric)) {
      state.selectedNodeId = null;
    }
    if (state.selectedTraceId && !traceById(state.selectedTraceId, fabric)) {
      state.selectedTraceId = null;
    }
    rememberedDiskTrace(fabric);
    ensureSelectionForMode(fabric);
    pruneSelectionTrail(fabric);
    renderFocusStrip(fabric);
    if (state.mode === "impact") {
      elements.mapPanel.innerHTML = renderImpactMode(fabric);
    } else if (state.mode === "trace") {
      elements.mapPanel.innerHTML = renderTraceMode(fabric);
    } else if (state.mode === "disk") {
      elements.mapPanel.innerHTML = renderDiskPathMode(fabric);
    } else if (state.mode === "topology" && containerHidden()) {
      window.SasFabricTopology?.release();
      elements.mapPanel.innerHTML = "";
    } else if (state.mode === "topology") {
      // The drawing pins what the inspector shows; serials and disk identities
      // for its search come from the inventory snapshot of the same scope.
      // The layout takes the box it is drawn in; the scroll position is kept.
      elements.mapPanel.innerHTML = window.SasFabricTopology
        ? window.SasFabricTopology.render(fabric, {
          expanded: state.expandedSlotLists,
          selection: currentSelectionRef(),
          inventory: state.snapshot,
          formatTimestamp,
          openEvidencePanels: state.openEvidencePanels,
          enclosureHref: (id) => scopedUrl("sas-fabric", { includeMode: true, enclosureId: id }),
          width: elements.mapPanel.clientWidth,
          // The box's height limit (78vh in the stylesheet), not rounded.
          height: (window.innerHeight || 0) * 0.78,
        })
        : '<div class="warning-item muted compact">The Topology view did not load. Reload the page.</div>';
      window.SasFabricTopology?.mount(elements.mapPanel, pageScroll);
    } else {
      elements.mapPanel.innerHTML = renderLanesMode(fabric);
    }
    renderInspector(fabric);
  }

  const FOCUS_ATTRIBUTES = [
    "data-fabric-node",
    "data-fabric-trace",
    "data-fabric-mode-target",
    "data-fabric-breadcrumb",
    "data-fabric-trace-home",
    "data-fabric-expand-slots",
    "data-fabric-topology-link",
    "data-fabric-alias-edit",
    "data-fabric-alias-input",
    "data-fabric-alias-cancel",
    "data-fabric-alias-clear",
    "data-fabric-diagnostic-page",
    "data-fabric-diagnostic-key",
    "data-fabric-diagnostic-filter-key",
    "data-fabric-diagnostic-type-key",
    "data-fabric-diagnostic-severity-key",
    "data-fabric-diagnostic-confidence-key",
    // The event sample's keyboard-scrollable region, keyed per table (#1428).
    "data-fabric-diagnostic-scroll-key",
  ];

  function attributeSelector(name, value) {
    return `[${name}="${String(value).replace(/["\\]/g, "\\$&")}"]`;
  }

  function rememberFocus() {
    const active = document.activeElement;
    if (!active || typeof active.getAttribute !== "function" || typeof active.closest !== "function") {
      return null;
    }
    const container = active.closest("#fabric-map-panel, #fabric-inspector-body, #fabric-focus-strip");
    if (!container || typeof container.querySelectorAll !== "function") {
      return null;
    }
    const selector = FOCUS_ATTRIBUTES
      .filter((name) => active.hasAttribute(name))
      .map((name) => attributeSelector(name, active.getAttribute(name)))
      .join("");
    if (!selector) {
      return null;
    }
    const matches = Array.from(container.querySelectorAll(selector));
    return {
      container,
      selector,
      index: Math.max(0, matches.indexOf(active)),
      selectionStart: Number.isInteger(active.selectionStart) ? active.selectionStart : null,
      selectionEnd: Number.isInteger(active.selectionEnd) ? active.selectionEnd : null,
    };
  }

  function restoreFocus(memory) {
    if (!memory) {
      return;
    }
    const matches = Array.from(memory.container.querySelectorAll(memory.selector));
    const target = matches[memory.index] || matches[0];
    if (!target || typeof target.focus !== "function") {
      return;
    }
    target.focus({ preventScroll: true });
    if (memory.selectionStart !== null && typeof target.setSelectionRange === "function") {
      target.setSelectionRange(memory.selectionStart, memory.selectionEnd ?? memory.selectionStart);
    }
  }

  function rememberScroll(element) {
    if (!element) {
      return null;
    }
    return { element, top: element.scrollTop || 0, left: element.scrollLeft || 0 };
  }

  function restoreScroll(memory) {
    if (!memory) {
      return;
    }
    if (memory.element.scrollTop !== memory.top) {
      memory.element.scrollTop = memory.top;
    }
    if (memory.element.scrollLeft !== memory.left) {
      memory.element.scrollLeft = memory.left;
    }
  }

  // Scrollable regions inside the rebuilt panels (the event sample table) are
  // recreated unscrolled; keep each one's offset by its per-table key (#1428).
  const SCROLL_REGION_ATTRIBUTE = "data-fabric-diagnostic-scroll-key";

  function rememberRegionScroll(container) {
    if (!container || typeof container.querySelectorAll !== "function") {
      return [];
    }
    const seen = new Map();
    return Array.from(container.querySelectorAll(`[${SCROLL_REGION_ATTRIBUTE}]`))
      .map((region) => {
        const key = region.getAttribute(SCROLL_REGION_ATTRIBUTE) || "";
        const index = seen.get(key) || 0;
        seen.set(key, index + 1);
        return { container, key, index, left: region.scrollLeft || 0, top: region.scrollTop || 0 };
      })
      .filter((memory) => memory.left || memory.top);
  }

  function restoreRegionScroll(memory) {
    const region = Array.from(memory.container.querySelectorAll(attributeSelector(SCROLL_REGION_ATTRIBUTE, memory.key)))[memory.index];
    if (!region) {
      return;
    }
    if (region.scrollLeft !== memory.left) {
      region.scrollLeft = memory.left;
    }
    if (region.scrollTop !== memory.top) {
      region.scrollTop = memory.top;
    }
  }

  function renderInteractionGuards() {
    const disabled = state.offline || state.loading;
    elements.refreshButton.disabled = disabled;
    elements.systemSelect.disabled = disabled || list(state.snapshot.systems).length <= 1;
    elements.enclosureSelect.disabled = disabled || list(state.snapshot.enclosures).length <= 1;
    const inert = !fabricScopeIsCurrent();
    elements.mapPanel.inert = inert;
    elements.inspectorBody.inert = inert;
    elements.focusStrip.inert = inert;
  }

  let topologyAttached = false;
  function clearFabricSelection() {
    state.selectedTraceId = null;
    state.selectedNodeId = null;
    state.selectionTrail = [];
  }
  function attachTopology() {
    if (topologyAttached || containerHidden() || !window.SasFabricTopology) return;
    topologyAttached = true;
    window.SasFabricTopology.attach(elements.mapPanel, elements.topologySearch, elements.topologySearchStatus, { clearSelection: clearFabricSelection, requestRender: render });
  }

  function render() {
    const focusMemory = rememberFocus();
    const scrollMemory = [rememberScroll(elements.mapPanel), rememberScroll(elements.inspectorBody)];
    const regionScrollMemory = [
      ...rememberRegionScroll(elements.mapPanel),
      ...rememberRegionScroll(elements.inspectorBody),
    ];
    const pageScroll = { x: window.scrollX || 0, y: window.scrollY || 0 };
    renderInteractionGuards();
    renderSelectors();
    renderSummary();
    renderStatus();
    renderWarnings();
    renderModeChrome();
    renderFabricWritePolicyNotice();
    renderFabricReadUiAuth();
    if (state.mode === "topology" && state.fabric && state.fabric.available !== false) attachTopology();
    renderMap(pageScroll);
    ensureSelectedSmartSummary();
    syncLocation();
    scrollMemory.forEach(restoreScroll);
    regionScrollMemory.forEach(restoreRegionScroll);
    if (typeof window.scrollTo === "function" && (window.scrollX !== pageScroll.x || window.scrollY !== pageScroll.y)) {
      window.scrollTo(pageScroll.x, pageScroll.y);
    }
    restoreFocus(focusMemory);
  }

  function applySnapshot(snapshot) {
    state.snapshot = snapshot;
    state.selectedSystemId = snapshot.selected_system_id;
    state.selectedEnclosureId = snapshot.selected_enclosure_id;
    syncFabricWritePolicyFromSnapshot(snapshot);
    pruneSmartCache();
  }

  function applyFabric(fabric, snapshot, {
    systemId = state.selectedSystemId,
    enclosureId = state.selectedEnclosureId,
  } = {}) {
    // Only an unspecified target can take the server's choice.
    const system = systemId ?? snapshot?.selected_system_id;
    const shelf = enclosureId ?? snapshot?.selected_enclosure_id;
    if (!matchesFabricScope(snapshot, fabric, system, shelf)) {
      state.fabricScopeReady = false;
      state.loadError = "Inventory and Storage Fabric did not match the requested system and enclosure.";
      return false;
    }
    if (system !== state.selectedSystemId || shelf !== state.selectedEnclosureId) {
      clearFabricSelection();
      state.selectedDiskTraceId = null;
      state.expandedSlotLists = {};
      state.diagnosticTables = {};
    }
    state.fabric = fabric;
    applySnapshot(snapshot);
    state.loadError = state.error = null;
    state.fabricScopeReady = true;
    return true;
  }

  function cancelStaleRefetch() {
    if (state.staleRefetchTimer !== null) {
      window.clearTimeout(state.staleRefetchTimer);
      state.staleRefetchTimer = null;
    }
  }

  // One delayed re-read after a stale-hit picks up the background refresh the
  // API started (#1158). It belongs to the load that scheduled it: any newer
  // load, selection change or navigation retires it, and an open alias editor
  // skips it rather than discarding the draft.
  function scheduleStaleRefetch(requestToken, delayMs = FABRIC_STALE_REFETCH_DELAY_MS) {
    cancelStaleRefetch();
    if (state.offline || state.pageHidden) {
      return;
    }
    state.staleRefetchTimer = window.setTimeout(() => {
      state.staleRefetchTimer = null;
      if (requestToken !== state.refreshRequestToken || state.loading || state.aliasEditObjectId) {
        return;
      }
      void refreshFabric(false, { revalidation: true });
    }, delayMs);
  }

  async function refreshFabric(force = false, {
    revalidation = false,
    systemId = state.selectedSystemId,
    enclosureId = state.selectedEnclosureId,
  } = {}) {
    if (state.offline) return;
    cancelStaleRefetch();
    const requestToken = ++state.refreshRequestToken;
    const target = { systemId, enclosureId, force };
    state.fabricScopeReady = false;
    state.loading = true;
    state.loadError = state.error = state.retryMessage = null;
    if (systemId !== state.selectedSystemId || enclosureId !== state.selectedEnclosureId) {
      closeAliasEditor();
      renderSelectors();
    }
    if (state.fabric) {
      renderStatus();
      renderInteractionGuards();
    } else {
      render();
    }
    try {
      const readBoth = () => Promise.all([
        fetchJson(scopedUrl("/api/inventory", target)),
        fetchJson(scopedUrl("/api/sas-fabric", target)),
      ]);
      const [snapshot, fabric] = force
        ? await readBoth()
        : await uiShared.retryBusyRead(readBoth, {
          isCurrent: () => requestToken === state.refreshRequestToken,
          onRetry: (attempt, delayMs) => {
            state.retryMessage = uiShared.busyReadRetryMessage(attempt, delayMs);
            renderStatus();
          },
          wait: (delayMs) => new Promise((resolve) => window.setTimeout(resolve, delayMs)),
        });
      if (requestToken !== state.refreshRequestToken) {
        return;
      }
      state.retryMessage = null;
      if (!applyFabric(fabric, snapshot, target)) return;
      // A completed inventory refresh retries earlier SMART failures without
      // discarding a kept prior reading while the new read is in flight.
      Object.keys(state.smartSummaries).forEach((key) => {
        const entry = state.smartSummaries[key];
        if (entry?.data?.available === false || entry?.keptAfter || entry?.transient) {
          entry.requestedAt = 0;
          delete entry.retryNotBefore;
        }
      });
      if (!revalidation && fabricHasStaleHit(fabric)) {
        scheduleStaleRefetch(requestToken);
      }
    } catch (error) {
      if (requestToken === state.refreshRequestToken) {
        state.retryMessage = null;
        state.loadError = state.error = error.message || String(error);
        if (!force && error?.status === 503 && Number.isFinite(error?.retryAfterSeconds)) {
          scheduleStaleRefetch(requestToken, (Math.max(1, error.retryAfterSeconds) + 1) * 1000);
        }
      }
    } finally {
      if (requestToken === state.refreshRequestToken) {
        state.loading = false;
        state.retryMessage = null;
        render();
      }
    }
  }

  elements.modeButtons.forEach((button) => {
    button.addEventListener("click", () => {
      const mode = button.dataset.fabricMode;
      if (!modeIds.has(mode)) {
        return;
      }
      const current = currentSelectionRef();
      const forceSelection = (mode === "disk" && current?.kind !== "trace")
        || (mode === "disk" && traceById(current?.id)?.kind !== "bay")
        || (mode === "impact" && (current?.kind !== "trace" || traceById(current?.id)?.kind !== "path"));
      if (mode === "topology" && state.mode !== "topology") {
        clearFabricSelection();
      }
      state.mode = mode;
      closeAliasEditor();
      ensureSelectionForMode(state.fabric, { force: forceSelection, mode });
      render();
    });
  });

  elements.refreshButton.addEventListener("click", () => {
    void refreshFabric(false);
  });

  elements.systemSelect.addEventListener("change", () => {
    void refreshFabric(false, { systemId: elements.systemSelect.value, enclosureId: null });
  });

  elements.enclosureSelect.addEventListener("change", () => {
    void refreshFabric(false, { enclosureId: elements.enclosureSelect.value });
  });

  function handleFabricActivation(target) {
    if (!target || !fabricScopeIsCurrent()) {
      return;
    }
    const modeTargetButton = target.closest("[data-fabric-mode-target]");
    if (modeTargetButton) {
      const mode = modeTargetButton.dataset.fabricModeTarget;
      if (modeIds.has(mode)) {
        state.mode = mode;
      }
      closeAliasEditor();
      state.selectionTrail = [];
      const traceId = modeTargetButton.dataset.fabricTrace || "";
      const nodeId = modeTargetButton.dataset.fabricNode || "";
      if (traceId) {
        setSelectionRef({ kind: "trace", id: traceId }, { pushTrail: false });
      } else if (nodeId) {
        setSelectionRef({ kind: "node", id: nodeId }, { pushTrail: false });
      } else {
        ensureSelectionForMode(state.fabric, { force: true });
      }
      render();
      return;
    }
    const aliasEditButton = target.closest("[data-fabric-alias-edit]");
    if (aliasEditButton) {
      if (fabricWriteBlockedByPolicy()) {
        render();
        return;
      }
      openAliasEditor(aliasEditButton.dataset.fabricAliasEdit);
      render();
      window.requestAnimationFrame(() => {
        const input = document.querySelector("[data-fabric-alias-input]");
        if (input instanceof HTMLInputElement) {
          input.focus();
          input.select();
        }
      });
      return;
    }
    if (target.closest("#fabric-smart-retry-button")) {
      const slotNumber = selectedSmartSlotNumber();
      const entry = smartSummaryEntryForSlot(slotNumber);
      if (entry?.timedOut && !entry.loading && !entry.refreshing) {
        entry.requestedAt = 0;
        ensureSelectedSmartSummary();
        render();
      }
      return;
    }
    const aliasCancelButton = target.closest("[data-fabric-alias-cancel]");
    if (aliasCancelButton) {
      cancelAliasEdit();
      return;
    }
    const aliasClearButton = target.closest("[data-fabric-alias-clear]");
    if (aliasClearButton) {
      const form = aliasClearButton.closest("[data-fabric-alias-form]");
      if (form instanceof HTMLFormElement) {
        void saveAliasFromForm(form, { clear: true });
      }
      return;
    }
    const diagnosticPageButton = target.closest("[data-fabric-diagnostic-page]");
    if (diagnosticPageButton) {
      const key = diagnosticPageButton.dataset.fabricDiagnosticKey || "";
      const tableState = diagnosticTableState(key);
      const action = diagnosticPageButton.dataset.fabricDiagnosticPage || "1";
      if (action === "prev") {
        tableState.page = Math.max(1, Number(tableState.page || 1) - 1);
      } else if (action === "next") {
        tableState.page = Number(tableState.page || 1) + 1;
      } else {
        tableState.page = Math.max(1, Number(action) || 1);
      }
      tableState.open = true;
      refreshDiagnosticTable(key, diagnosticPageButton.closest("[data-fabric-diagnostic-table-key]"));
      return;
    }
    const expandButton = target.closest("[data-fabric-expand-slots]");
    if (expandButton) {
      const key = expandButton.dataset.fabricExpandSlots || "";
      state.expandedSlotLists[key] = !state.expandedSlotLists[key];
      if (!refreshSlotList(key, expandButton)) {
        render();
      }
      return;
    }
    const traceHomeButton = target.closest("[data-fabric-trace-home]");
    if (traceHomeButton) {
      state.selectionTrail = [];
      state.selectedNodeId = null;
      state.selectedTraceId = resolveTraceId(null);
      closeAliasEditor();
      render();
      return;
    }
    const breadcrumbButton = target.closest("[data-fabric-breadcrumb]");
    if (breadcrumbButton) {
      const index = Number(breadcrumbButton.dataset.fabricBreadcrumb);
      const ref = Number.isInteger(index) ? state.selectionTrail[index] : null;
      if (setSelectionRef(ref, { pushTrail: false })) {
        state.selectionTrail = state.selectionTrail.slice(0, index);
        render();
      }
      return;
    }
    const traceButton = target.closest("[data-fabric-trace]");
    if (traceButton) {
      const traceId = traceButton.dataset.fabricTrace || "";
      if (setSelectionRef({ kind: "trace", id: traceId })) {
        if (state.mode === "trace") {
          traceButton.scrollIntoView({ block: "nearest" });
        }
        render();
      }
      return;
    }
    const nodeButton = target.closest("[data-fabric-node]");
    if (nodeButton) {
      const nodeId = nodeButton.dataset.fabricNode || "";
      if (setSelectionRef({ kind: "node", id: nodeId })) {
        render();
      }
    }
  }

  document.addEventListener("click", (event) => {
    const target = event.target instanceof Element ? event.target : event.target?.parentElement;
    handleFabricActivation(target);
  });

  if (elements.authForm) {
    elements.authForm.addEventListener("submit", (event) => {
      void submitFabricReadUiSignIn(event);
    });
  }
  if (elements.authSignOut) {
    elements.authSignOut.addEventListener("click", signOutFabricReadUi);
  }

  document.addEventListener("submit", (event) => {
    const form = event.target instanceof HTMLFormElement ? event.target : null;
    if (!form?.matches("[data-fabric-alias-form]")) {
      return;
    }
    event.preventDefault();
    void saveAliasFromForm(form);
  });

  document.addEventListener("input", (event) => {
    const target = event.target instanceof HTMLInputElement ? event.target : null;
    if (target?.matches("[data-fabric-alias-input]")) {
      if (state.aliasEditObjectId && target.dataset.fabricAliasObject === state.aliasEditObjectId) {
        state.aliasEditGeneration += 1;
        state.aliasDraft = target.value;
      }
      return;
    }
    if (!target?.matches("[data-fabric-diagnostic-filter-key]")) {
      return;
    }
    const key = target.dataset.fabricDiagnosticFilterKey || "";
    const tableState = diagnosticTableState(key);
    tableState.filter = target.value || "";
    tableState.page = 1;
    tableState.open = true;
    refreshDiagnosticTable(key, target.closest("[data-fabric-diagnostic-table-key]"));
  });

  document.addEventListener("change", (event) => {
    const target = event.target instanceof HTMLSelectElement ? event.target : null;
    if (!target?.matches("[data-fabric-diagnostic-type-key], [data-fabric-diagnostic-severity-key], [data-fabric-diagnostic-confidence-key]")) {
      return;
    }
    const key = target.dataset.fabricDiagnosticTypeKey
      || target.dataset.fabricDiagnosticSeverityKey
      || target.dataset.fabricDiagnosticConfidenceKey
      || "";
    const tableState = diagnosticTableState(key);
    if (target.matches("[data-fabric-diagnostic-type-key]")) {
      tableState.type = target.value || "all";
    } else if (target.matches("[data-fabric-diagnostic-severity-key]")) {
      tableState.severity = target.value || "all";
    } else {
      tableState.confidence = target.value || "all";
    }
    tableState.page = 1;
    tableState.open = true;
    refreshDiagnosticTable(key, target.closest("[data-fabric-diagnostic-table-key]"));
  });

  document.addEventListener("toggle", (event) => {
    const details = event.target instanceof HTMLDetailsElement ? event.target : null;
    if (!details) {
      return;
    }
    if (details.matches("[data-fabric-evidence-key]")) {
      const key = details.dataset.fabricEvidenceKey || "";
      if (details.open) {
        state.openEvidencePanels.add(key);
      } else {
        state.openEvidencePanels.delete(key);
      }
      return;
    }
    if (!details.matches("[data-fabric-diagnostic-table-key]")) {
      return;
    }
    const key = details.dataset.fabricDiagnosticTableKey || "";
    diagnosticTableState(key).open = details.open;
  }, true);

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !state.aliasEditObjectId) {
      return;
    }
    const target = event.target instanceof Element ? event.target : event.target?.parentElement;
    if (!target?.closest("[data-fabric-alias-form]")) {
      return;
    }
    event.preventDefault();
    cancelAliasEdit();
  });

  if (typeof window.addEventListener === "function") {
    window.addEventListener("pagehide", () => {
      state.pageHidden = true;
      cancelStaleRefetch();
      cancelStaleAgeCheck();
    });
    window.addEventListener("pageshow", (event) => {
      if (!event.persisted) {
        return;
      }
      state.pageHidden = false;
      // A bfcache restore keeps the old DOM and timestamps, but pagehide
      // retired its timers. Re-evaluate before the one optional network read.
      renderStatus();
      if (!state.loading && fabricHasStaleHit(state.fabric)) {
        scheduleStaleRefetch(state.refreshRequestToken);
      }
    });
  }

  if (!state.offline && state.fabric && state.selectedSystemId && !fabricScopeIsCurrent(false)) {
    state.fabric = null;
    state.fabricScopeReady = false;
  }
  ensureSelectionForMode(state.fabric);
  render();
  if (!state.fabric) {
    void refreshFabric(false);
  } else if (fabricHasStaleHit(state.fabric)) {
    scheduleStaleRefetch(state.refreshRequestToken);
  }
})();
