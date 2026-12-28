// Pure SMART value formatters for the main page: the detail rows, the SMART
// tooltip and the heat map read their text from here. No DOM, no state and
// no requests. app.js takes its names from here, so base.html loads this
// script first and the saved HTML copy inlines it before app.js.
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  } else {
    root.AppSmartFormatters = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  const ANNUALIZED_MIN_POWER_ON_HOURS = 24 * 30;

  // A SMART field listed in the summary's unread_fields was reported in a form
  // that could not be read: it is "not read", neither absent ("n/a") nor zero.
  // The summary API already takes an inventory reading of the same field when
  // it has one, so the page does not fill a listed field from the slot.
  function smartFieldNotRead(smartEntry, ...fields) {
    const unread = smartEntry?.data?.unread_fields;
    return Array.isArray(unread) && fields.some((field) => unread.includes(field));
  }

  // `formatted` unless it is a no-value text and one of `fields` was not read.
  function smartNotReadOr(smartEntry, fields, formatted) {
    const noValue = ["n/a", "Unavailable", "Loading..."].includes(formatted);
    return noValue && smartFieldNotRead(smartEntry, ...fields) ? "not read" : formatted;
  }

  function formatTemperatureValue(slot, smartEntry) {
    const notRead = smartFieldNotRead(smartEntry, "temperature_c");
    const temperature = smartEntry?.data?.temperature_c ?? (notRead ? null : slot.temperature_c);
    if (Number.isInteger(temperature)) {
      return `${temperature} C`;
    }
    if (notRead) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  // The server dates the self-test list in UTC. People read their own time, after the result.
  function formatSmartTestOverview(text) {
    const match = /^Overview (\S+): ([^]*)$/.exec(text || "");
    const read = match ? new Date(match[1]) : null;
    return read && Number.isFinite(read.getTime()) ? `${match[2]} (list read ${read.toLocaleString()})` : text;
  }

  function formatLastSmartTestValue(slot, smartEntry) {
    const data = smartEntry?.data;
    if (smartFieldNotRead(smartEntry, "last_test_type", "last_test_status")) {
      return "not read";
    }
    if (slot.smart_test_overview && !(data?.last_test_type && data?.last_test_status)) return data?.last_test_status || data?.last_test_type || formatSmartTestOverview(slot.smart_test_overview);
    const testType = data?.last_test_type || slot.last_smart_test_type;
    const testStatus = data?.last_test_status || slot.last_smart_test_status;
    const ageHours = data?.last_test_age_hours;
    const lifetimeNotRead = smartFieldNotRead(smartEntry, "last_test_lifetime_hours", "last_test_age_hours");
    const lifetimeHours = data?.last_test_lifetime_hours ?? (lifetimeNotRead ? null : slot.last_smart_test_lifetime_hours);

    if (testType && testStatus) {
      let suffix = "";
      if (Number.isInteger(ageHours)) {
        suffix = ` (${ageHours}h ago)`;
      } else if (Number.isInteger(lifetimeHours)) {
        suffix = ` (@ ${lifetimeHours}h)`;
      } else if (lifetimeNotRead) {
        suffix = " (time not read)";
      }
      return `${testType}: ${testStatus}${suffix}`;
    }

    if (smartEntry?.loading) {
      return "Loading...";
    }

    return "n/a";
  }

  function formatPowerOnValue(smartEntry) {
    const hours = smartEntry?.data?.power_on_hours;
    const days = smartEntry?.data?.power_on_days;
    if (Number.isInteger(hours)) {
      return Number.isInteger(days) ? `${hours} hr (${days} d)` : `${hours} hr`;
    }
    // Reported in a form that could not be read: neither absent nor zero.
    const unread = smartEntry?.data?.unread_fields;
    if (Array.isArray(unread) && (unread.includes("power_on_hours") || unread.includes("power_on_days"))) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return smartEntry?.data?.message ? "Unavailable" : "n/a";
  }

  function formatPowerCycleValue(smartEntry) {
    return formatOptionalCount(smartEntry?.data?.power_cycle_count, smartEntry, "power_cycle_count");
  }

  function formatPowerOnResetsValue(smartEntry) {
    return formatOptionalCount(smartEntry?.data?.power_on_resets, smartEntry, "power_on_resets");
  }

  function formatSectorSizeValue(slot, smartEntry) {
    const sizes = [["Logical", "logical_block_size"], ["Physical", "physical_block_size"]].map(([label, field]) => {
      const notRead = smartFieldNotRead(smartEntry, field);
      return { label, notRead, value: smartEntry?.data?.[field] ?? (notRead ? null : slot?.[field]) };
    });
    if (sizes.every(({ value }) => Number.isInteger(value))) {
      return sizes.map(({ label, value }) => `${label} ${value} B`).join(" / ");
    }
    if (sizes.some(({ notRead }) => notRead)) {
      return sizes.map(({ label, value, notRead }) => (Number.isInteger(value) ? `${label} ${value} B` : notRead ? `${label} not read` : null))
        .filter(Boolean).join(" / ");
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return smartEntry?.data?.message ? "Unavailable" : "n/a";
  }

  function formatRotationValue(smartEntry) {
    const rpm = smartEntry?.data?.rotation_rate_rpm;
    if (rpm === 0) {
      return "SSD";
    }
    if (Number.isInteger(rpm)) {
      return `${rpm} rpm`;
    }
    if (smartFieldNotRead(smartEntry, "rotation_rate_rpm")) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatFormFactorValue(smartEntry) {
    const formFactor = smartEntry?.data?.form_factor;
    if (formFactor) {
      return formFactor;
    }
    if (smartFieldNotRead(smartEntry, "form_factor")) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatBooleanFlagValue(value, smartEntry, trueLabel = "Enabled", falseLabel = "Disabled") {
    if (value === true) {
      return trueLabel;
    }
    if (value === false) {
      return falseLabel;
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatCacheFlagValue(value, smartEntry) {
    return formatBooleanFlagValue(value, smartEntry);
  }

  function formatReadCacheValue(smartEntry) {
    return smartNotReadOr(smartEntry, ["read_cache_enabled"],
      formatCacheFlagValue(smartEntry?.data?.read_cache_enabled, smartEntry));
  }

  function formatWritebackCacheValue(smartEntry) {
    return smartNotReadOr(smartEntry, ["writeback_cache_enabled"],
      formatCacheFlagValue(smartEntry?.data?.writeback_cache_enabled, smartEntry));
  }

  function formatTrimSupportedValue(smartEntry) {
    return formatBooleanFlagValue(smartEntry?.data?.trim_supported, smartEntry, "Supported", "Not Supported");
  }

  function formatHexIdentifier(value) {
    if (value === null || value === undefined || value === "") {
      return null;
    }
    const text = String(value).trim().split(/error:/i, 1)[0].trim();
    if (!text) {
      return null;
    }
    if (/^0x[0-9a-f]+$/i.test(text)) {
      return text.toLowerCase();
    }
    if (/^[0-9a-f]+$/i.test(text)) {
      return `0x${text.toLowerCase()}`;
    }
    return null;
  }

  function formatTransportValue(smartEntry) {
    const transport = smartEntry?.data?.transport_protocol;
    if (transport) {
      return transport;
    }
    if (smartFieldNotRead(smartEntry, "transport_protocol")) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatLogicalUnitIdValue(slot, smartEntry) {
    if (smartFieldNotRead(smartEntry, "logical_unit_id")) {
      return "not read";
    }
    const logicalUnitId = smartEntry?.data?.logical_unit_id || slot?.logical_unit_id || slot?.multipath?.lunid;
    const formatted = formatHexIdentifier(logicalUnitId);
    if (formatted) {
      return formatted;
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatSasAddressValue(slot, smartEntry) {
    if (smartFieldNotRead(smartEntry, "sas_address")) {
      return "not read";
    }
    const sasAddress = smartEntry?.data?.sas_address || slot?.sas_address;
    const formatted = formatHexIdentifier(sasAddress);
    if (formatted) {
      return formatted;
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatMetricBytes(value) {
    if (!Number.isFinite(value) || value <= 0) {
      return null;
    }
    const suffixes = ["B", "KB", "MB", "GB", "TB", "PB", "EB"];
    let size = value;
    let suffixIndex = 0;
    while (size >= 1000 && suffixIndex < suffixes.length - 1) {
      size /= 1000;
      suffixIndex += 1;
    }
    const fractionDigits = size >= 100 || suffixIndex === 0 ? 0 : size >= 10 ? 1 : 2;
    return `${size.toFixed(fractionDigits)} ${suffixes[suffixIndex]}`;
  }

  function formatOptionalCount(value, smartEntry, field = null) {
    if (Number.isInteger(value)) {
      return value.toLocaleString();
    }
    if (field && smartFieldNotRead(smartEntry, field)) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatEnduranceValue(smartEntry) {
    const remaining = smartEntry?.data?.endurance_remaining_percent;
    const used = smartEntry?.data?.endurance_used_percent;
    if (Number.isInteger(remaining) && Number.isInteger(used)) {
      return `${remaining}% remaining (${used}% used)`;
    }
    if (Number.isInteger(remaining)) {
      return `${remaining}% remaining`;
    }
    if (Number.isInteger(used)) {
      return `${used}% used`;
    }
    if (smartFieldNotRead(smartEntry, "endurance_used_percent", "endurance_remaining_percent")) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatAvailableSpareValue(smartEntry) {
    const spare = smartEntry?.data?.available_spare_percent;
    const threshold = smartEntry?.data?.available_spare_threshold_percent;
    if (Number.isInteger(spare) && Number.isInteger(threshold)) {
      return `${spare}% (threshold ${threshold}%)`;
    }
    if (Number.isInteger(spare)) {
      return smartFieldNotRead(smartEntry, "available_spare_threshold_percent") ? `${spare}% (threshold not read)` : `${spare}%`;
    }
    if (smartFieldNotRead(smartEntry, "available_spare_percent", "available_spare_threshold_percent")) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatBytesValue(value, smartEntry) {
    const formatted = formatMetricBytes(value);
    if (formatted) {
      return formatted;
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatBytesWrittenValue(smartEntry) {
    return smartNotReadOr(smartEntry, ["bytes_written"], formatBytesValue(smartEntry?.data?.bytes_written, smartEntry));
  }

  function formatBytesReadValue(smartEntry) {
    return smartNotReadOr(smartEntry, ["bytes_read"], formatBytesValue(smartEntry?.data?.bytes_read, smartEntry));
  }

  function computeAnnualizedBytes(totalBytes, powerOnHours, minimumHours = ANNUALIZED_MIN_POWER_ON_HOURS) {
    const bytes = nullableMetricNumber(totalBytes);
    const hours = nullableMetricNumber(powerOnHours);
    if (!Number.isFinite(bytes) || !Number.isFinite(hours) || hours < minimumHours || hours <= 0) {
      return null;
    }
    return Math.round(bytes * 24 * 365 / hours);
  }

  function formatAnnualizedReadValue(smartEntry) {
    const annualizedRead = smartEntry?.data?.annualized_bytes_read
      ?? computeAnnualizedBytes(
        smartEntry?.data?.bytes_read,
        smartEntry?.data?.power_on_hours
      );
    const formatted = formatMetricBytes(annualizedRead);
    if (formatted) {
      return `${formatted}/yr`;
    }
    if (smartFieldNotRead(smartEntry, "annualized_bytes_read")) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatAnnualizedWriteValue(smartEntry) {
    const formatted = formatMetricBytes(smartEntry?.data?.annualized_bytes_written);
    if (formatted) {
      return `${formatted}/yr`;
    }
    if (smartFieldNotRead(smartEntry, "annualized_bytes_written")) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatEstimatedRemainingWriteValue(smartEntry) {
    return smartNotReadOr(smartEntry, ["estimated_remaining_bytes_written"],
      formatBytesValue(smartEntry?.data?.estimated_remaining_bytes_written, smartEntry));
  }

  function formatReadCommandsValue(smartEntry) {
    return formatOptionalCount(smartEntry?.data?.read_commands, smartEntry, "read_commands");
  }

  function formatWriteCommandsValue(smartEntry) {
    return formatOptionalCount(smartEntry?.data?.write_commands, smartEntry, "write_commands");
  }

  function formatReadErrorCountValue(smartEntry) {
    if (smartEntry?.data?.read_error_count !== undefined && smartEntry?.data?.read_error_count !== null) {
      return formatOptionalCount(smartEntry?.data?.read_error_count, smartEntry);
    }
    return formatOptionalCount(smartEntry?.data?.uncorrected_read_errors, smartEntry);
  }

  function formatWriteErrorCountValue(smartEntry) {
    if (smartEntry?.data?.write_error_count !== undefined && smartEntry?.data?.write_error_count !== null) {
      return formatOptionalCount(smartEntry?.data?.write_error_count, smartEntry);
    }
    return formatOptionalCount(smartEntry?.data?.uncorrected_write_errors, smartEntry);
  }

  function readErrorCountLabel(smartEntry) {
    return Number.isInteger(smartEntry?.data?.read_error_count) ? "Read Error Count" : "Uncorrected Read";
  }

  function writeErrorCountLabel(smartEntry) {
    return Number.isInteger(smartEntry?.data?.write_error_count) ? "Write Error Count" : "Uncorrected Write";
  }

  function formatMediaErrorsValue(smartEntry) {
    return formatOptionalCount(smartEntry?.data?.media_errors, smartEntry, "media_errors");
  }

  function formatPredictiveErrorsValue(smartEntry) {
    return formatOptionalCount(smartEntry?.data?.predictive_errors, smartEntry);
  }

  function formatNonMediumErrorsValue(smartEntry) {
    return formatOptionalCount(smartEntry?.data?.non_medium_errors, smartEntry);
  }

  function formatUnsafeShutdownsValue(smartEntry) {
    return formatOptionalCount(smartEntry?.data?.unsafe_shutdowns, smartEntry, "unsafe_shutdowns");
  }

  function formatHardwareResetsValue(smartEntry) {
    return formatOptionalCount(smartEntry?.data?.hardware_resets, smartEntry, "hardware_resets");
  }

  function formatInterfaceCrcErrorsValue(smartEntry) {
    return formatOptionalCount(smartEntry?.data?.interface_crc_errors, smartEntry, "interface_crc_errors");
  }

  // The server turns every source's failure words into FAILED and keeps the
  // original words beside it. Words it does not know are no clear result.
  function formatSmartHealthStatusValue(smartEntry) {
    if (smartEntry?.data?.retainedHealth === "failed" || (smartEntry?.data?.smartctl_exit_status & 24)) return "FAILED";
    const status = smartEntry?.data?.smart_health_status;
    const words = smartEntry?.data?.smart_health_words;
    if (status) {
      if (!["FAILED", "PASSED", "PASS", "OK", "HEALTHY", "N/A"].includes(status.toUpperCase())) {
        return `no clear result (${status})`;
      }
      return words && words !== "FAILED!" ? `${status} (${words})` : words || status;
    }
    if (smartFieldNotRead(smartEntry, "smart_health_status")) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatAttachedSasAddressValue(slot, smartEntry) {
    if (smartFieldNotRead(smartEntry, "attached_sas_address")) {
      return "not read";
    }
    const formatted = formatHexIdentifier(
      smartEntry?.data?.attached_sas_address || slot?.raw_status?.attached_sas_address
    );
    if (formatted && formatted !== "0x0") {
      return formatted;
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatLinkRateValue(smartEntry) {
    const linkRate = smartEntry?.data?.negotiated_link_rate;
    if (linkRate) {
      return linkRate;
    }
    if (smartFieldNotRead(smartEntry, "negotiated_link_rate")) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatNamespaceIdentifierValue(value, smartEntry) {
    if (value) {
      return value;
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatNamespaceNguidValue(smartEntry) {
    return smartNotReadOr(smartEntry, ["namespace_nguid"],
      formatNamespaceIdentifierValue(smartEntry?.data?.namespace_nguid, smartEntry));
  }

  function formatNamespaceEui64Value(slot, smartEntry) {
    const namespaceEui64 = smartEntry?.data?.namespace_eui64;
    const persistentId = slot?.gptid;
    if (
      namespaceEui64 &&
      (!persistentId || namespaceEui64.toLowerCase() !== String(persistentId).toLowerCase())
    ) {
      return namespaceEui64;
    }
    if (smartFieldNotRead(smartEntry, "namespace_eui64")) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatFirmwareValue(smartEntry) {
    const firmwareVersion = smartEntry?.data?.firmware_version;
    if (firmwareVersion) {
      return firmwareVersion;
    }
    if (smartFieldNotRead(smartEntry, "firmware_version")) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatProtocolVersionValue(smartEntry) {
    const protocolVersion = smartEntry?.data?.protocol_version;
    if (protocolVersion) {
      return protocolVersion;
    }
    if (smartFieldNotRead(smartEntry, "protocol_version")) {
      return "not read";
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatThresholdTemperatureValue(value, smartEntry) {
    if (Number.isInteger(value)) {
      return `${value} C`;
    }
    if (smartEntry?.loading) {
      return "Loading...";
    }
    return "n/a";
  }

  function formatWarningTemperatureValue(smartEntry) {
    return smartNotReadOr(smartEntry, ["warning_temperature_c"],
      formatThresholdTemperatureValue(smartEntry?.data?.warning_temperature_c, smartEntry));
  }

  function formatCriticalTemperatureValue(smartEntry) {
    return smartNotReadOr(smartEntry, ["critical_temperature_c"],
      formatThresholdTemperatureValue(smartEntry?.data?.critical_temperature_c, smartEntry));
  }

  function appendSmartTooltipMetrics(lines, slot, smartEntry) {
    if (smartEntry?.loading) {
      lines.push("SMART: loading...");
      if (smartEntry.retryNote) lines.push(smartEntry.retryNote);
      return;
    }
    for (const [label, value, skipUnavailable] of [
      ["Temp", formatTemperatureValue(slot, smartEntry)],
      ["SMART", formatSmartHealthStatusValue(smartEntry)],
      ["Power On", formatPowerOnValue(smartEntry), true],
      ["Wear", formatEnduranceValue(smartEntry)],
      ["Spare", formatAvailableSpareValue(smartEntry)],
      ["Reads", formatBytesReadValue(smartEntry)],
      ["Writes", formatBytesWrittenValue(smartEntry)],
      ["Annualized Read", formatAnnualizedReadValue(smartEntry)],
      ["Annualized Write", formatAnnualizedWriteValue(smartEntry)],
      ["Est. TBW Left", formatEstimatedRemainingWriteValue(smartEntry)],
      ["Media Errors", formatMediaErrorsValue(smartEntry)],
      ["Predictive Errors", formatPredictiveErrorsValue(smartEntry)],
      ["Transport", formatTransportValue(smartEntry)],
      ["Protocol", formatProtocolVersionValue(smartEntry)],
      ["Firmware", formatFirmwareValue(smartEntry)],
      ["Link Rate", formatLinkRateValue(smartEntry)],
      ["Attached SAS", formatAttachedSasAddressValue(slot, smartEntry)],
    ]) {
      if (value !== "n/a" && (!skipUnavailable || value !== "Unavailable")) {
        lines.push(`${label}: ${value}`);
      }
    }
  }

  function nullableMetricNumber(value) {
    // Missing observations and non-numeric types must not become measured zero.
    if (typeof value !== "number" && typeof value !== "string") {
      return null;
    }
    if (typeof value === "string" && value.trim() === "") {
      return null;
    }
    const numeric = Number(value);
    return Number.isFinite(numeric) ? numeric : null;
  }

  const usable = (x) => /^(?:unknown|none|n\/a|[0_]+|01234567(?:89abcdef)?|123456789012|to be filled by o\.e\.m\.|(?:sd|hd|vd|xvd)[a-z]+\d*|(?:a?da|nvd|sg|dm-)\d+|nvme\d+(?:n\d+)?|mpx\..*|\/.*)$/.test(x) ? "" : x;

  // The request key may contain a path. A colour needs a shared disk ID, with no contradiction.
  function canonicalLun(value, offline) {
    if (typeof value !== "string" || /[^\x00-\x7f]/.test(value)) return "";
    const raw = value.trim().toLowerCase();
    let lun = raw.replace(/^(?:scsi-)?(?:wwn-)?(?:naa\.)?/, "");
    if (offline && lun.includes("...")) return usable(lun);
    if (/^(?:none|null|na|n\/a|n\.a\.|unknown|unavailable|empty|default|unset|invalid|(?:0x)?(?:0[0\W_]*|3(?:0{16}|0{32})))$/.test(lun)) return "";
    const hex = lun.startsWith("0x");
    if (hex) lun = /^0x[0-9a-f]{1,255}$/.test(lun) ? lun.slice(2) : "";
    if (!/^[a-z0-9_+.-]{1,255}$/.test(lun)) return "";
    lun = lun.replace(/^3(?=(?:[a-f0-9]{16}|[a-f0-9]{32})$)/, "");
    if ((!hex && raw === lun && !usable(lun)) || /^01234567(?:89abcdef)?$/.test(lun)) return "";
    // SMART readings come without hex padding, as the server's comparison allows.
    return /^[a-f0-9]+$/.test(lun) ? lun.replace(/^0+(?=.)/, "") : lun;
  }

  function diskIds(disk, offline = false) {
    const clean = (x) => String(x ?? "").trim().toLowerCase();
    const id = clean(disk?.gptid);
    const persistent = /^(?:wwn-|naa\.|eui\.|nvme-eui\.|scsi-3)?(?:0x)?[a-f\d]{16,32}$|^(?:gptid\/)?[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$|^diskid\/disk-.+/.test(id);
    return [usable(clean(disk?.serial)), canonicalLun(disk?.logical_unit_id, offline),
      persistent || (offline && id.includes("...")) ? usable(id) : ""];
  }

  function smartDiskId(disk) {
    const ids = diskIds(disk);
    return ids.some(Boolean) ? JSON.stringify(ids) : null;
  }

  function sameDisk(a, b, offline) {
    const left = diskIds(a, offline), right = diskIds(b, offline);
    return left.some((v, i) => v && right[i]) && left.every((v, i) => !v || !right[i] || v === right[i]);
  }

  const tick = () => globalThis.performance?.now() ?? Date.now();
  const remaining = (data, capture) => 3600000 - (capture != null ? Date.parse(capture) - data.health_read_at
    : data.health_age_ms + (data.received == null ? 0 : Math.max(0, tick() - data.received, Date.now() - data.receivedWall)));

  // At most two background pickups run across all kinds; a selected bay may use one more.
  const pickupLanes = { bg: { active: 0, limit: 2, queue: [] }, fg: { active: 0, limit: 1, queue: [] } };
  const cancelledSignal = (signal) => Boolean(signal?.aborted && signal.reason?.name !== "TimeoutError");
  const pickupDropped = (signal, isCurrent) => Boolean(globalThis.document?.hidden || cancelledSignal(signal) || isCurrent?.() === false);

  // A follow-up has its own deadline from its start; page cancellation ends it too.
  function pickupSignal(first, timeoutMs) {
    const cancel = new AbortController(), follow = () => { if (first.reason?.name !== "TimeoutError") cancel.abort(first.reason); };
    if (first?.aborted) follow(); else first?.addEventListener("abort", follow, { once: true });
    let timer = null;
    const done = () => { if (timer !== null) clearTimeout(timer); first?.removeEventListener("abort", follow); };
    if (AbortSignal.any) return { signal: AbortSignal.any([cancel.signal, AbortSignal.timeout(timeoutMs)]), done };
    const err = () => (typeof DOMException === "function" ? new DOMException("signal timed out", "TimeoutError") : Object.assign(new Error("signal timed out"), { name: "TimeoutError" }));
    if (!cancel.signal.aborted) timer = setTimeout(() => cancel.abort(err()), timeoutMs);
    return { signal: cancel.signal, done };
  }

  function drainPickups(lane) {
    for (let i = 0; lane.active < lane.limit && i < lane.queue.length; ) {
      const job = lane.queue[i], pool = job.pool;
      if (pickupDropped(job.signal, job.isCurrent)) { lane.queue.splice(i, 1)[0].resolve(); continue; }
      if (pool && pool.active >= pool.limit) {
        if (!pool.wake.includes(lane.retry ||= () => drainPickups(lane))) pool.wake.push(lane.retry);
        i += 1; continue;
      }
      lane.queue.splice(i, 1); lane.active += 1; if (pool) pool.active += 1;
      const sig = pickupSignal(job.signal, job.timeoutMs);
      Promise.resolve().then(() => job.request(sig.signal)).catch(() => (cancelledSignal(job.signal) ? undefined : null))
        .finally(() => { sig.done(); lane.active -= 1; if (pool) { pool.active -= 1; pool.wake.splice(0).forEach((fn) => fn()); } drainPickups(lane); })
        .then(job.resolve);
    }
  }

  // Only the server knows the age. Pick up the already running refresh once per response.
  async function collectSmart(payload, request, signal, options = null) {
    const isBatch = Array.isArray(payload?.summaries), background = isBatch || Boolean(options?.background);
    const kind = options?.kind || (isBatch ? "batch" : "view"), wave = options?.wave ?? null, live = !cancelledSignal(signal) && options?.isCurrent?.() !== false;
    if (live && background && wave !== null) pickupLanes.bg.queue = pickupLanes.bg.queue.filter((job) => job.kind !== kind || job.wave === wave || (job.resolve(), false));
    const rows = isBatch ? payload.summaries.map(item => item.summary) : [payload];
    if (!rows.some(d => d?.refresh_pending === true)) return payload;
    const lane = background ? pickupLanes.bg : pickupLanes.fg;
    const fresh = new Promise((resolve) => {
      const enqueue = () => {
        if (pickupDropped(signal, options?.isCurrent)) { resolve(); return; }
        const job = { kind, wave, signal, isCurrent: options?.isCurrent, pool: options?.pool, timeoutMs: isBatch ? 30000 : 15000, request, resolve };
        if (background) lane.queue.push(job);
        else {
          // Hovering asks for one bay after another. The latest goes first, and older ones are due again later.
          lane.queue.unshift(job);
          lane.queue.splice(3).forEach((old) => old.resolve());
        }
        drainPickups(lane);
      };
      if (live && options?.after) options.after.then(enqueue); else enqueue();
    });
    if (!isBatch) { payload.pickup = fresh; return payload; }
    const answers = fresh.then(batch => new Map((batch?.summaries || []).map(item => [item.slot, item.summary])));
    for (const { slot, summary } of payload.summaries) summary.pickup = answers.then(map => map.get(slot));
    return payload;
  }

  function result(data) {
    if (!data?.available || !data.health_read_at || data.unavailable_reason || data.layout_bounds === "unavailable") return null;
    if ((data.smartctl_exit_status & 24) || data.smart_health_status === "FAILED") return "failed";
    if (data.unread_fields?.includes("smart_health_status") || (data.smartctl_exit_status & 3)) return null;
    return /^(passed|pass|ok|healthy)$/i.test(data.smart_health_status) ? "passed" : null;
  }

  function mergeSmartReading(previous, next) {
    if (next?.health_read_at && next.received == null) next = { ...next, received: tick(), receivedWall: Date.now() };
    const old = previous?.retainedHealth || result(previous), incoming = next?.retainedHealth || result(next);
    if (!old || !smartDiskId(previous) || (next?.health_read_at && !sameDisk(previous, next))) return next;
    if (incoming && (next.health_read_at > previous.health_read_at
        || (next.health_read_at === previous.health_read_at && incoming === "failed"))
        && (incoming === "failed" || remaining(next) > 0)) return next;
    const fields = next?.available && next.health_read_at >= previous.health_read_at ? next : previous;
    const reason = !incoming && next && (next.message || (next.unread_fields?.includes("smart_health_status")
      ? "Health not read" : next.smart_health_status || (next.available ? "Health not reported" : null)));
    const keptNote = reason ? `Latest SMART read: ${reason}` : previous.keptNote;
    return { ...fields, keptNote, receivedWall: previous.receivedWall,
      smart_health_status: previous.smart_health_status, smart_health_words: previous.smart_health_words,
      health_read_at: previous.health_read_at, health_age_ms: previous.health_age_ms, received: previous.received,
      retainedHealth: old, unread_fields: fields.unread_fields?.filter((field) => field !== "smart_health_status") };
  }

  function diskHealthView(slot, data, capture) {
    const base = slot?.non_identify_state || slot?.state || "unknown";
    const silent = base === "unknown" && (!slot?.health || /^(unknown!?|n\/a|noncritical)$/i.test(slot.health));
    const word = data?.retainedHealth || result(data);
    if (!word || slot?.identity_state === "unknown" || !sameDisk(slot, data, capture != null)) {
      return { state: base, label: silent ? "Health not reported" : "" };
    }
    const failed = word === "failed", left = remaining(data, capture), label = `SMART ${word}`;
    return { state: failed ? "fault" : silent && left > 0 ? "healthy" : base, at: data.health_read_at,
      label: failed || left > 0 ? label : "Last SMART passed", badge: failed || (silent && left > 0) ? label : "",
      expires: !failed && left > 0 ? left : null };
  }

  return {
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
  };
});
