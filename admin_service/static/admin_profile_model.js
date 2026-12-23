// Pure profile and layout model for the admin page (#1345): bay matrices and
// their text form, ordering detection, preview rows and drive scale, and the
// slot label, slot size and list text fields. No DOM, no requests and no page
// state. admin.js binds these names from here, so base.html loads this script
// before admin.js.
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  } else {
    root.AdminProfileModel = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  function countSlots(layout) {
    return (Array.isArray(layout) ? layout : []).reduce(
      (total, row) => total + (Array.isArray(row) ? row.filter((value) => Number.isInteger(value)).length : 0),
      0
    );
  }

  function buildRectangularProfileLayout(rows, columns, slotCount, ordering = "row-major-bottom") {
    const safeRows = Math.max(1, Number(rows) || 1);
    const safeColumns = Math.max(1, Number(columns) || 1);
    const maxSlots = safeRows * safeColumns;
    const safeSlotCount = Math.max(1, Math.min(Number(slotCount) || maxSlots, maxSlots));
    const layout = Array.from({ length: safeRows }, () => []);
    const rowIndices = String(ordering || "").endsWith("-top")
      ? Array.from({ length: safeRows }, (_, index) => index)
      : Array.from({ length: safeRows }, (_, index) => safeRows - 1 - index);
    let nextSlot = 0;

    if (String(ordering || "").startsWith("column-major")) {
      for (let columnIndex = 0; columnIndex < safeColumns; columnIndex += 1) {
        rowIndices.forEach((rowIndex) => {
          if (nextSlot >= safeSlotCount) {
            return;
          }
          layout[rowIndex].push(nextSlot);
          nextSlot += 1;
        });
      }
      return layout;
    }

    rowIndices.forEach((rowIndex) => {
      for (let columnIndex = 0; columnIndex < safeColumns; columnIndex += 1) {
        if (nextSlot >= safeSlotCount) {
          return;
        }
        layout[rowIndex].push(nextSlot);
        nextSlot += 1;
      }
    });
    return layout;
  }

  // The number printed on a chassis's first bay. Layouts store bays counted from
  // 0; a layout without its own number uses the site-wide one.
  function firstBayNumber(profile, siteFirstBay = 0) {
    return Number.isInteger(profile?.slot_number_base) ? profile.slot_number_base : siteFirstBay;
  }

  function padBay(number, width) {
    return number < 0 ? String(number) : String(number).padStart(width, "0");
  }

  // Adds to every number in typed layout text, so each bay keeps its place.
  function shiftLayoutNumbers(text, difference) {
    const bays = /(?<![^\s,])-?\d+(?![^\s,])/g;
    const width = Math.max(2, ...(text.match(bays) || []).map((bay) => String(Number(bay) + difference).length));
    return text.replace(bays, (bay) => padBay(Number(bay) + difference, width));
  }

  function describeHighestBay(layout, firstBay) {
    const slots = layout.flat().filter((value) => Number.isInteger(value));
    const highest = Math.max(...slots);
    return highest < slots.length
      ? ""
      : `The highest bay is ${highest + firstBay}, but ${slots.length} bays counted from ${firstBay} end at ${slots.length - 1 + firstBay}. That is right for one part of a larger chassis or for skipped numbers.`;
  }

  // viewSlots is null when the view's layout is only guessed.
  function describeBaysOutsideView(slots, viewSlots, firstBay) {
    const list = (matches) => [...new Set(slots.map(Number))].filter(matches)
      .sort((left, right) => left - right).map((slot) => slot + firstBay).join(", ");
    const below = list((slot) => slot < 0);
    const absent = list((slot) => slot >= 0 && viewSlots && !viewSlots.includes(slot));
    return [
      below && `Bays here start at ${firstBay}, so this can't be saved: ${below}. Change the line to a bay number shown in the preview.`,
      absent && `Saved but not shown, because this view has no such bay: ${absent}.`,
    ].filter(Boolean).join(" ");
  }

  function serializeProfileLayoutText(layout, firstBay = 0) {
    const previewRows = Array.isArray(layout) ? layout : [];
    const widestSlot = previewRows
      .flat()
      .filter((value) => Number.isInteger(value))
      .reduce((widest, value) => Math.max(widest, String(value + firstBay).length), 2);
    return previewRows
      .map((row) => (Array.isArray(row) ? row : [])
        .map((slotValue) => {
          if (slotValue === null || slotValue === undefined) {
            return "--";
          }
          return padBay(slotValue + firstBay, widestSlot);
        })
        .join(" "))
      .join("\n");
  }

  function parseProfileLayoutText(value, rows, columns, slotCount, firstBay = 0) {
    const safeRows = Math.max(1, Number(rows) || 1);
    const safeColumns = Math.max(1, Number(columns) || 1);
    const safeSlotCount = Math.max(1, Number(slotCount) || 1);
    const rawLines = String(value || "").split(/\r?\n/);
    while (rawLines.length > 1 && !rawLines[rawLines.length - 1].trim()) {
      rawLines.pop();
    }

    if (rawLines.length > safeRows) {
      return { layout: null, error: `Custom matrix expects ${safeRows} row${safeRows === 1 ? "" : "s"}.` };
    }
    while (rawLines.length < safeRows) {
      rawLines.push("");
    }

    const seenSlots = new Set();
    let populatedSlots = 0;
    const normalizedRows = [];
    for (let rowIndex = 0; rowIndex < rawLines.length; rowIndex += 1) {
      const trimmedLine = rawLines[rowIndex].trim();
      const tokens = trimmedLine ? trimmedLine.split(/[,\s]+/) : [];
      if (tokens.length > safeColumns) {
        return {
          layout: null,
          error: `Row ${rowIndex + 1} cannot be wider than ${safeColumns} column${safeColumns === 1 ? "" : "s"}.`,
        };
      }
      const normalizedRow = [];
      for (const token of tokens) {
        if (/^(--|-|gap|empty|x|\.)$/i.test(token)) {
          normalizedRow.push(null);
          continue;
        }
        if (!/^-?\d+$/.test(token)) {
          return { layout: null, error: `Custom matrix token "${token}" is not a slot number or "--".` };
        }
        const slotNumber = Number.parseInt(token, 10) - firstBay;
        if (slotNumber < 0) {
          return { layout: null, error: `Bay ${slotNumber + firstBay} is below the first bay number (${firstBay}). Set First bay number to the lowest number on the chassis, then type the numbers again.` };
        }
        if (seenSlots.has(slotNumber)) {
          return { layout: null, error: `Custom matrix repeats slot ${slotNumber + firstBay}.` };
        }
        seenSlots.add(slotNumber);
        normalizedRow.push(slotNumber);
        populatedSlots += 1;
      }
      normalizedRows.push(normalizedRow);
    }

    if (populatedSlots !== safeSlotCount) {
      return {
        layout: null,
        error: `Custom matrix must contain exactly ${safeSlotCount} visible slot number${safeSlotCount === 1 ? "" : "s"}.`,
      };
    }
    return { layout: normalizedRows, error: null };
  }

  function layoutsEqual(leftRows, rightRows) {
    return JSON.stringify(leftRows || []) === JSON.stringify(rightRows || []);
  }

  function detectGeneratedLayoutOrdering(layout, rows, columns, slotCount) {
    const generatedOrderings = [
      "row-major-bottom",
      "row-major-top",
      "column-major-bottom",
      "column-major-top",
    ];
    for (const ordering of generatedOrderings) {
      if (layoutsEqual(layout, buildRectangularProfileLayout(rows, columns, slotCount, ordering))) {
        return ordering;
      }
    }
    return null;
  }

  function buildProfileRows(profile) {
    if (Array.isArray(profile.slot_layout) && profile.slot_layout.length) {
      return profile.slot_layout;
    }
    const slotCount = Number(profile.slot_count) || (Number(profile.rows) || 1) * (Number(profile.columns) || 1);
    return buildRectangularProfileLayout(profile.rows, profile.columns, slotCount, "row-major-bottom");
  }

  function normalizeProfilePreviewRows(rows) {
    return Array.isArray(rows) ? rows.filter((row) => Array.isArray(row)) : [];
  }

  function normalizeProfilePreviewRowGroups(profile) {
    return (Array.isArray(profile?.row_groups) ? profile.row_groups : [])
      .map((value) => Number(value))
      .filter((value) => Number.isInteger(value) && value > 0);
  }

  function inferProfilePreviewDriveScale(profile, slotCount) {
    if (profile?.bay_size === "3.5" || profile?.bay_size === "2.5") {
      return profile.bay_size;
    }
    if (profile?.face_style === "top-loader" || profile?.face_style === "unifi-drive") {
      return "3.5";
    }
    if (slotCount <= 2) {
      return "2.5";
    }
    if (profile?.face_style === "front-drive" || profile?.face_style === "rear-drive") {
      return "3.5";
    }
    return "default";
  }

  function inferProfilePreviewLayoutMode(profile, rows, slotCount, driveScale) {
    const rowCount = normalizeProfilePreviewRows(rows).length;
    const faceStyle = profile?.face_style || "generic";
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

  function buildProfilePreviewGeometry(profile, previewRows, columnCount) {
    const rows = normalizeProfilePreviewRows(previewRows);
    const slotCount = Number(profile?.slot_count) || countSlots(rows);
    const driveScale = inferProfilePreviewDriveScale(profile, slotCount);
    return {
      faceStyle: profile?.face_style || "generic",
      latchEdge: profile?.latch_edge || "bottom",
      baySize: profile?.bay_size || null,
      rowGroups: normalizeProfilePreviewRowGroups(profile),
      rows,
      columnCount: Math.max(1, Number(columnCount) || 1),
      slotCount,
      driveScale,
      layoutMode: inferProfilePreviewLayoutMode(profile, rows, slotCount, driveScale),
    };
  }

  function splitProfilePreviewRowIntoGroups(row, geometry) {
    const groups = Array.isArray(geometry?.rowGroups) ? geometry.rowGroups : [];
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

  function profilePreviewBreakpoints(rowGroups) {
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

  function profilePreviewFlatGroupedTemplate(slotCount, breakpoints) {
    const columns = [];
    for (let index = 0; index < slotCount; index += 1) {
      columns.push("minmax(0, 1fr)");
      if (breakpoints.includes(index + 1)) {
        columns.push("8px");
      }
    }
    return columns.join(" ");
  }

  function slugify(value, fallback = "item") {
    const normalized = String(value || "")
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9_-]+/g, "-")
      .replace(/^-+|-+$/g, "");
    return normalized || fallback;
  }

  function splitDelimitedLines(value) {
    const seen = new Set();
    return String(value || "")
      .split(/[\r\n,]+/)
      .map((item) => item.trim())
      .filter((item) => {
        if (!item || seen.has(item)) {
          return false;
        }
        seen.add(item);
        return true;
      });
  }

  function serializeDelimitedLines(values) {
    return Array.isArray(values) ? values.filter(Boolean).join("\n") : "";
  }

  function normalizeSlotLabelMap(rawMap) {
    const source = rawMap && typeof rawMap === "object" ? rawMap : {};
    const normalized = {};
    Object.entries(source).forEach(([rawKey, rawValue]) => {
      const slotNumber = Number.parseInt(rawKey, 10);
      const label = String(rawValue || "").trim();
      if (!Number.isNaN(slotNumber) && label) {
        normalized[slotNumber] = label;
      }
    });
    return normalized;
  }

  const ALLOWED_M2_SIZES = new Set(["2230", "2242", "2260", "2280", "22110"]);

  function normalizeSlotSizeMap(rawMap) {
    const source = rawMap && typeof rawMap === "object" ? rawMap : {};
    const normalized = {};
    Object.entries(source).forEach(([rawKey, rawValue]) => {
      const slotNumber = Number.parseInt(rawKey, 10);
      const sizeLabel = String(rawValue || "").trim();
      if (!Number.isNaN(slotNumber) && ALLOWED_M2_SIZES.has(sizeLabel)) {
        normalized[slotNumber] = sizeLabel;
      }
    });
    return normalized;
  }

  function parseSlotLabelsText(value, firstBay = 0) {
    const parsed = {};
    String(value || "")
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean)
      .forEach((line) => {
        const match = line.match(/^(-?\d+)\s*[:=]\s*(.+)$/);
        if (!match) {
          return;
        }
        const slotNumber = Number.parseInt(match[1], 10) - firstBay;
        const label = String(match[2] || "").trim();
        if (!Number.isNaN(slotNumber) && label) {
          parsed[slotNumber] = label;
        }
      });
    return parsed;
  }

  function serializeSlotLabelsText(slotLabels, firstBay = 0) {
    return Object.entries(normalizeSlotLabelMap(slotLabels))
      .sort((left, right) => Number(left[0]) - Number(right[0]))
      .map(([slotNumber, label]) => `${Number(slotNumber) + firstBay}=${label}`)
      .join("\n");
  }

  function parseSlotSizesText(value, firstBay = 0) {
    const parsed = {};
    String(value || "")
      .split(/\r?\n/)
      .map((line) => line.trim())
      .filter(Boolean)
      .forEach((line) => {
        const match = line.match(/^(-?\d+)\s*[:=]\s*(\d{4,5})$/);
        if (!match) {
          return;
        }
        const slotNumber = Number.parseInt(match[1], 10) - firstBay;
        const sizeLabel = String(match[2] || "").trim();
        if (!Number.isNaN(slotNumber) && ALLOWED_M2_SIZES.has(sizeLabel)) {
          parsed[slotNumber] = sizeLabel;
        }
      });
    return parsed;
  }

  function serializeSlotSizesText(slotSizes, firstBay = 0) {
    return Object.entries(normalizeSlotSizeMap(slotSizes))
      .sort((left, right) => Number(left[0]) - Number(right[0]))
      .map(([slotNumber, sizeLabel]) => `${Number(slotNumber) + firstBay}=${sizeLabel}`)
      .join("\n");
  }

  function buildSequentialLayout(rows, columns, slotCount) {
    // Top-down, left-to-right numbering with every row padded to the full width.
    const safeColumns = Math.max(1, Number(columns) || 1);
    return buildRectangularProfileLayout(rows, safeColumns, slotCount, "row-major-top").map((row) =>
      row.concat(Array.from({ length: safeColumns - row.length }, () => null))
    );
  }

  function storageViewKindLabel(storageView) {
    if (storageView?.kind === "ses_enclosure") {
      return "Saved Chassis View";
    }
    return "Virtual Storage View";
  }

  return {
    firstBayNumber, shiftLayoutNumbers, describeHighestBay, describeBaysOutsideView,
    countSlots, buildRectangularProfileLayout, serializeProfileLayoutText, parseProfileLayoutText,
    layoutsEqual, detectGeneratedLayoutOrdering, buildProfileRows, normalizeProfilePreviewRows,
    normalizeProfilePreviewRowGroups, inferProfilePreviewDriveScale, buildProfilePreviewGeometry,
    splitProfilePreviewRowIntoGroups, profilePreviewBreakpoints, profilePreviewFlatGroupedTemplate,
    slugify, splitDelimitedLines, buildSequentialLayout, storageViewKindLabel,
    serializeDelimitedLines, normalizeSlotLabelMap, ALLOWED_M2_SIZES, normalizeSlotSizeMap,
    parseSlotLabelsText, serializeSlotLabelsText, parseSlotSizesText, serializeSlotSizesText,
  };
});
