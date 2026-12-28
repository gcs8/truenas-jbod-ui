globalThis.SasFabricViewCopy = (function () {
  function buildFabricViewCopy(fabric, platformLabel, fabricKind, modeCopy, coreModeCopy) {
    const modeLabels = { lanes: "Storage Lanes", impact: "Impact Map", trace: "Physical Trace", disk: "Disk Path" };
    const storageLaneStages = {
      controller: "Source",
      paths: "Storage Paths",
      expanders: "Transport Detail",
      enclosures: "Enclosures / Views",
      bays: "Mapped Bays",
    };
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
        laneStages: storageLaneStages,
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
        laneStages: storageLaneStages,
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

  return { buildFabricViewCopy };
})();
