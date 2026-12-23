// Render saved-view tiles, position M.2 modules and place state chips on live and saved bays.
// The page supplies its occupancy, escaping and state-label helpers; no DOM is needed here.
(function (root, createTiles) {
  if (typeof module === "object" && module.exports) {
    module.exports = createTiles;
  } else {
    root.createStorageViewTiles = createTiles;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function ({ slotOccupancy, escapeHtml, stateLabel }) {
  function storageViewRuntimeTilePrimary(slot, selectedView) {
    const occupancy = slotOccupancy(slot);
    if (occupancy !== "present") {
      return occupancy === "unknown" ? "Unknown" : "Empty";
    }
    if (selectedView?.kind === "nvme_carrier" || selectedView?.kind === "boot_devices") {
      return slot.device_name || slot.serial || slot.pool_name || "Matched disk";
    }
    return slot.serial || slot.device_name || slot.pool_name || "Matched disk";
  }

  function storageViewRuntimeTileSummary(slot, selectedView) {
    const occupancy = slotOccupancy(slot);
    if (occupancy === "unknown") {
      return slot.description || "Whether this slot holds a disk is not known.";
    }
    if (occupancy === "empty") {
      return selectedView?.kind === "nvme_carrier"
        ? "No live disk matched yet."
        : "No live disk is currently landing in this storage-view slot.";
    }
    if (selectedView?.kind === "nvme_carrier") {
      return [
        slot.device_name && slot.serial ? slot.serial : null,
        slot.pool_name ? `pool ${slot.pool_name}` : null,
      ].filter(Boolean).join(" • ") || "Matched from live inventory.";
    }
    return [
      slot.device_name || null,
      slot.pool_name ? `pool ${slot.pool_name}` : null,
      slot.transport_address || null,
    ].filter(Boolean).join(" • ");
  }

  function buildNvmeRuntimeTileMarkup(slot, selectedView) {
    const slotLabel = slot?.slot_label || `Slot ${Number(slot?.slot_index ?? 0) + 1}`;
    const slotSize = slot?.slot_size || "";
    const primary = storageViewRuntimeTilePrimary(slot, selectedView);
    const summary = storageViewRuntimeTileSummary(slot, selectedView);
    const lengthTag = formatNvmeFormFactorTag(slotSize);
    return `
      <span class="slot-status-led" aria-hidden="true"></span>
      <div class="storage-view-runtime-card storage-view-runtime-card--nvme" data-slot-size="${escapeHtml(slotSize)}">
        <span class="storage-view-runtime-card-hole" aria-hidden="true"></span>
        <div class="storage-view-runtime-card-content">
          <div class="storage-view-runtime-card-head">
            <span class="storage-view-runtime-card-slot">${escapeHtml(slotLabel)}</span>
            <span class="storage-view-runtime-card-size-chip">${escapeHtml(lengthTag)}</span>
          </div>
          <span class="storage-view-runtime-card-device">${escapeHtml(primary)}</span>
          <span class="storage-view-runtime-card-summary">${escapeHtml(summary)}</span>
        </div>
        <span class="storage-view-runtime-card-latch" aria-hidden="true"></span>
      </div>
    `;
  }

  function buildSatadomRuntimeTileMarkup(slot, selectedView) {
    const slotLabel = slot?.slot_label || `Slot ${Number(slot?.slot_index ?? 0) + 1}`;
    const primary = storageViewRuntimeTilePrimary(slot, selectedView);
    const summary = storageViewRuntimeTileSummary(slot, selectedView);
    const tertiary = storageViewRuntimeTertiaryLabel(slot);
    return `
      <span class="slot-status-led" aria-hidden="true"></span>
      <div class="storage-view-runtime-card storage-view-runtime-card--satadom">
        <div class="storage-view-runtime-card-photo-wrap" aria-hidden="true">
          <img class="storage-view-runtime-card-photo" src="/static/images/satadom-ml-3ie3-v2.png" alt="" loading="lazy" decoding="async">
        </div>
        <div class="storage-view-runtime-card-overlay">
          <div class="storage-view-runtime-card-label-plate">
            <div class="storage-view-runtime-card-head">
              <span class="storage-view-runtime-card-slot">${escapeHtml(slotLabel)}</span>
            </div>
            <span class="storage-view-runtime-card-device">${escapeHtml(primary)}</span>
          </div>
          <div class="storage-view-runtime-card-content storage-view-runtime-card-content--satadom">
            <span class="storage-view-runtime-card-summary">${escapeHtml(summary || stateLabel(slot))}</span>
            ${tertiary ? `<span class="storage-view-runtime-card-tertiary">${escapeHtml(tertiary)}</span>` : ""}
          </div>
        </div>
      </div>
    `;
  }

  function isSatadomBootTemplate(selectedView) {
    return selectedView?.kind === "boot_devices" && selectedView?.template_id === "satadom-pair-2";
  }

  function buildEmbeddedBootMediaRuntimeTileMarkup(slot) {
    const slotLabel = slot?.slot_label || `Slot ${Number(slot?.slot_index ?? 0) + 1}`;
    const occupancy = slotOccupancy(slot);
    const primary = occupancy === "present"
      ? (slot.device_name ? `/dev/${slot.device_name}` : slot.serial || "Embedded boot media")
      : "Embedded boot media";
    const summary = occupancy === "present"
      ? [
          slot.model || null,
          slot.size_human || "Capacity not read yet",
          slot.smart_device_type ? `smartctl -d ${slot.smart_device_type}` : null,
        ].filter(Boolean).join(" • ") || "Matched from live inventory."
      : occupancy === "unknown"
        ? (slot.description || "Whether this slot holds a disk is not known.")
        : "No live boot device is currently landing in this storage-view slot.";
    const tertiary = occupancy === "present"
      ? [
          slot.serial || null,
          slot.bus || null,
        ].filter(Boolean).join(" • ")
      : (slot?.smart_device_type ? `smartctl -d ${slot.smart_device_type}` : "");
    return `
      <span class="slot-status-led" aria-hidden="true"></span>
      <div class="storage-view-runtime-card storage-view-runtime-card--boot-media">
        <span class="storage-view-runtime-card-boot-chip storage-view-runtime-card-boot-chip--large" aria-hidden="true"></span>
        <span class="storage-view-runtime-card-boot-chip storage-view-runtime-card-boot-chip--small" aria-hidden="true"></span>
        <span class="storage-view-runtime-card-boot-connector" aria-hidden="true"></span>
        <div class="storage-view-runtime-card-overlay storage-view-runtime-card-overlay--boot-media">
          <div class="storage-view-runtime-card-label-plate storage-view-runtime-card-label-plate--boot-media">
            <div class="storage-view-runtime-card-head">
              <span class="storage-view-runtime-card-slot">${escapeHtml(slotLabel)}</span>
            </div>
            <span class="storage-view-runtime-card-device">${escapeHtml(primary)}</span>
          </div>
          <div class="storage-view-runtime-card-content storage-view-runtime-card-content--boot-media">
            <span class="storage-view-runtime-card-summary">${escapeHtml(summary || stateLabel(slot))}</span>
            ${tertiary ? `<span class="storage-view-runtime-card-tertiary storage-view-runtime-card-tertiary--boot-media">${escapeHtml(tertiary)}</span>` : ""}
          </div>
        </div>
      </div>
    `;
  }

  function formatNvmeFormFactorTag(slotSize) {
    const text = String(slotSize || "").trim();
    if (!text) {
      return "Form Factor: auto";
    }
    if (/^22\d{2,3}$/.test(text)) {
      return `Form Factor: ${text}`;
    }
    return `Form Factor: ${text}`;
  }

  const NVME_CARRIER_BOARD_LAYOUT = {
    width: 902,
    height: 526,
    imageSrc: "/static/images/hyper-m2-gen3-card.png",
    className: "",
    edgeNote: "PCIe edge / slot 1",
    connectorRight: 638,
    cardHeight: 56,
    holeInset: 8,
    defaultSlotSize: "2280",
    rowCenters: [55, 151, 247, 342],
    screwCenters: {
      "2242": 458,
      "2230": 506,
      "2260": 381,
      "2280": 312,
      "22110": 186,
      default: 312,
    },
  };

  const AOC_SLG4_2H8M2_BOARD_LAYOUT = {
    width: 800,
    height: 800,
    imageSrc: "/static/images/aoc-slg4-2h8m2.jpg",
    className: "is-aoc-slg4-2h8m2",
    edgeNote: "PCIe edge / M2-1 lower slot",
    connectorRight: 730,
    cardHeight: 58,
    holeInset: 8,
    defaultSlotSize: "2280",
    // Keep the overlays centered on the printed M.2 connector lanes.
    rowCenters: [278, 403],
    screwCenters: {
      "2230": 554,
      "2242": 554,
      "2260": 554,
      "2280": 374,
      "22110": 236,
      default: 374,
    },
  };

  function nvmeCarrierBoardLayout(surface) {
    if (surface?.template_id === "aoc-slg4-2h8m2-2" || surface?.id === "supermicro-aoc-slg4-2h8m2") {
      return AOC_SLG4_2H8M2_BOARD_LAYOUT;
    }
    return NVME_CARRIER_BOARD_LAYOUT;
  }

  function nvmeCarrierSlotMetrics(slot, orderIndex, boardLayout = NVME_CARRIER_BOARD_LAYOUT) {
    const slotSize = String(slot?.slot_size || "").trim();
    const screwCenterPx =
      boardLayout.screwCenters[slotSize]
      || boardLayout.screwCenters.default;
    const widthPx = boardLayout.connectorRight - screwCenterPx + boardLayout.holeInset;
    const centerPx =
      boardLayout.rowCenters[orderIndex]
      ?? boardLayout.rowCenters[boardLayout.rowCenters.length - 1];
    const topPx = centerPx - (boardLayout.cardHeight / 2);
    const leftPx = boardLayout.connectorRight - widthPx;
    return {
      left: `${(leftPx / boardLayout.width) * 100}%`,
      top: `${(topPx / boardLayout.height) * 100}%`,
      width: `${(widthPx / boardLayout.width) * 100}%`,
      minHeight: `${(boardLayout.cardHeight / boardLayout.height) * 100}%`,
    };
  }

  function storageViewRuntimeShortLabel(slot) {
    const occupancy = slotOccupancy(slot);
    if (occupancy !== "present") {
      // An unread bay is not an empty one (#1218).
      return occupancy === "unknown" ? "Unknown" : "Empty";
    }
    return slot.serial || slot.device_name || slot.pool_name || "Matched disk";
  }

  function storageViewRuntimeSecondaryLabel(slot) {
    const occupancy = slotOccupancy(slot);
    if (occupancy === "unknown") {
      return slot.description || "Whether this slot holds a disk is not known.";
    }
    if (occupancy === "empty") {
      return "No live disk is currently landing in this storage-view slot.";
    }
    return [
      slot.device_name || null,
      slot.pool_name ? `pool ${slot.pool_name}` : null,
      slot.transport_address || null,
    ].filter(Boolean).join(" • ");
  }

  function storageViewRuntimeTertiaryLabel(slot) {
    if (slotOccupancy(slot) !== "present") {
      return slot?.slot_size || "";
    }
    return [
      slot.slot_size || null,
      slot.placement_key || null,
    ].filter(Boolean).join(" • ");
  }

  // #913: prefer one full-size chip spot for the face. #1150/#1151: if
  // none clears every bay, place each bay separately before shrinking through
  // 20 and 16 px to a 12 px marker. Number, value, LED, latch and labels win.
  // No clear marker position returns null, never a least-overlap placement;
  // that bay keeps its accessible state name without a painted chip.
  function chooseStateChipSpot(bays, size = 24, inset = 6, scanOnly = false) {
    const overlaps = (a, b) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
    // #1145: a chip grazing a part by under a pixel still clears it.
    const covers = (a, b) => Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1
      && Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 1;
    let right = inset;
    let top = inset;
    bays.forEach((bay) => {
      const corner = { left: bay.width - inset - size, top: inset, right: bay.width - inset, bottom: inset + size };
      const blocking = bay.parts.filter((part) => overlaps(corner, part));
      if (blocking.length) {
        right = Math.max(right, Math.ceil(bay.width - Math.min(...blocking.map((part) => part.left))) + 4);
        top = Math.max(top, Math.ceil(Math.max(...blocking.map((part) => part.bottom))) + 4);
      }
    });
    const spots = {
      corner: (bay) => [bay.width - inset - size, inset],
      beside: (bay) => [bay.width - right - size, inset],
      under: (bay) => [bay.width - inset - size, top],
      middle: (bay) => [(bay.width - size) / 2, (bay.height - size) / 2],
      foot: (bay) => [(bay.width - size) / 2, bay.height - 10 - size],
      start: () => [inset, inset],
    };
    for (const [spot, place] of scanOnly ? [] : Object.entries(spots)) {
      let clear = true;
      for (const bay of bays) {
        const [left, chipTop] = place(bay);
        const chip = { left, top: chipTop, right: left + size, bottom: chipTop + size };
        if (left < 0 || chipTop < 0 || chip.right > bay.width || chip.bottom > bay.height
          || bay.parts.some((part) => covers(chip, part))) {
          clear = false;
          break;
        }
      }
      if (clear) {
        return { spot, hits: 0, right, top, size };
      }
    }
    // Free places touch a part's edge or the bay's 2px margin; quantize
    // obstacle coordinates to 0.5px so repeated bays collapse to one shape.
    const quantize = (value) => Math.round(value * 2);
    const shapeMap = new Map();
    for (const bay of bays) {
      let key = `${quantize(bay.width)},${quantize(bay.height)}`;
      for (const part of bay.parts) {
        key += `|${quantize(part.left)},${quantize(part.top)},${quantize(part.right)},${quantize(part.bottom)}`;
      }
      const existing = shapeMap.get(key);
      if (!existing) {
        shapeMap.set(key, {
          width: bay.width,
          maxWidth: bay.width,
          height: bay.height,
          parts: bay.parts.map((part) => ({ ...part })),
        });
      } else {
        if (bay.width < existing.width) existing.width = bay.width;
        if (bay.width > existing.maxWidth) existing.maxWidth = bay.width;
        if (bay.height < existing.height) existing.height = bay.height;
        for (let index = 0; index < bay.parts.length; index += 1) {
          const part = bay.parts[index];
          const merged = existing.parts[index];
          if (part.left < merged.left) merged.left = part.left;
          if (part.top < merged.top) merged.top = part.top;
          if (part.right > merged.right) merged.right = part.right;
          if (part.bottom > merged.bottom) merged.bottom = part.bottom;
        }
      }
    }
    const shapes = [...shapeMap.values()];
    const checkList = (list, chipTop, chipRight, chipSize) => list.every((bay) => {
      const left = bay.width - chipRight - chipSize;
      const chip = { left, top: chipTop, right: left + chipSize, bottom: chipTop + chipSize };
      return left >= 2 && chip.bottom <= bay.height - 2 && !bay.parts.some((part) => overlaps(chip, part));
    });
    const scanFree = (list, verify) => {
      for (const chipSize of (bays.length > 1 ? [size] : [size, 20, 16, 12]).filter((value) => value <= size)) {
        const tops = new Set([2]);
        const rights = new Set([2]);
        list.forEach((bay) => {
          tops.add(Math.floor(bay.height) - 2 - chipSize);
          rights.add(Math.floor(bay.width) - 2 - chipSize);
        });
        list.forEach((bay) => bay.parts.forEach((part) => {
          tops.add(Math.ceil(part.bottom)).add(Math.floor(part.top) - chipSize);
          rights.add(Math.ceil(bay.width - part.left)).add(Math.floor(bay.width - part.right) - chipSize);
          if (bay.maxWidth !== undefined && bay.maxWidth !== bay.width) {
            rights.add(Math.ceil(bay.maxWidth - part.left));
          }
        }));
        const order = (values) => [...values].filter((value) => value >= 2).sort((a, b) => a - b);
        for (const chipTop of order(tops)) {
          for (const chipRight of order(rights)) {
            if (checkList(list, chipTop, chipRight, chipSize)
              && (!verify || checkList(verify, chipTop, chipRight, chipSize))) {
              return { spot: "free", hits: 0, right: chipRight, top: chipTop, size: chipSize };
            }
          }
        }
      }
      return null;
    };
    const fastChoice = scanFree(shapes, shapes.length < bays.length ? bays : null);
    if (fastChoice || shapes.length === bays.length) {
      return fastChoice;
    }
    const exactShapes = [...new Map(bays.map((bay) => [JSON.stringify(bay), bay])).values()];
    return scanFree(exactShapes, null);
  }

  function scrollTileIntoShell(shell, tile) {
    if (!shell || !tile || shell.scrollWidth <= shell.clientWidth + 1) {
      return;
    }
    const shellRect = shell.getBoundingClientRect();
    const tileRect = tile.getBoundingClientRect();
    const left = shellRect.left + (shell.clientLeft || 0);
    const right = left + shell.clientWidth;
    if (tileRect.left < left || tileRect.width > shell.clientWidth) {
      shell.scrollLeft -= Math.ceil(left - tileRect.left);
    } else if (tileRect.right > right) {
      shell.scrollLeft += Math.ceil(tileRect.right - right);
    }
  }

  return {
    buildNvmeRuntimeTileMarkup, buildSatadomRuntimeTileMarkup, isSatadomBootTemplate,
    buildEmbeddedBootMediaRuntimeTileMarkup, nvmeCarrierBoardLayout, nvmeCarrierSlotMetrics,
    storageViewRuntimeShortLabel, storageViewRuntimeSecondaryLabel, storageViewRuntimeTertiaryLabel,
    chooseStateChipSpot, scrollTileIntoShell,
  };
});
