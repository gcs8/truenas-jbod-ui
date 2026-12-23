// Pure History sorting, windowing, counter-summary, rate and chart-geometry helpers for the main page.
// The page supplies its byte-formatting, numeric, escaping and timestamp helpers; no DOM, state or requests are used here.
(function (root, createHelpers) {
  if (typeof module === "object" && module.exports) {
    module.exports = createHelpers;
  } else {
    root.createHistoryViewHelpers = createHelpers;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function ({ formatMetricBytes, nullableMetricNumber, escapeHtml, formatTimestamp }) {
  function historyEventTypeLabel(eventType) {
    switch (eventType) {
      case "slot_state_changed":
        return "State Change";
      case "slot_identity_changed":
        return "Identity Change";
      case "slot_topology_changed":
        return "Topology Change";
      case "slot_multipath_changed":
        return "Multipath Change";
      default:
        return eventType || "History Event";
    }
  }

  function formatHistoryScalar(value) {
    if (value === null || value === undefined || value === "") {
      return "n/a";
    }
    if (value === true) {
      return "true";
    }
    if (value === false) {
      return "false";
    }
    return String(value);
  }

  function formatHistoryMetricValue(metricName, value) {
    const numericValue = nullableMetricNumber(value);
    if (numericValue === null) {
      return "n/a";
    }
    switch (metricName) {
      case "temperature_c":
        return `${numericValue} C`;
      case "bytes_read":
      case "bytes_written":
        return numericValue === 0 ? "0 B" : formatMetricBytes(numericValue) || "n/a";
      case "annualized_bytes_read":
      case "annualized_bytes_written": {
        const formatted = numericValue === 0 ? "0 B" : formatMetricBytes(numericValue);
        return formatted ? `${formatted}/yr` : "n/a";
      }
      case "power_on_hours": {
        const days = Math.floor(numericValue / 24);
        return `${numericValue} hr (${days} d)`;
      }
      default:
        return String(numericValue);
    }
  }

  function sampleTimestampMs(sample) {
    if (sample && typeof sample === "object") {
      const cache = sampleTimestampMs._cache || (sampleTimestampMs._cache = new WeakMap());
      if (cache.has(sample)) {
        return cache.get(sample);
      }
      const raw = sample.observed_at;
      const timestamp = typeof raw === "string" ? Date.parse(raw) : new Date(raw).getTime();
      const result = Number.isFinite(timestamp) ? timestamp : null;
      cache.set(sample, result);
      return result;
    }
    const timestamp = new Date(sample?.observed_at).getTime();
    return Number.isFinite(timestamp) ? timestamp : null;
  }

  function sortHistorySamplesAscending(samples) {
    const source = samples || [];
    const pairs = [];
    for (let index = 0; index < source.length; index += 1) {
      const sample = source[index];
      if (!Number.isFinite(nullableMetricNumber(sample?.value))) {
        continue;
      }
      const ts = sampleTimestampMs(sample);
      pairs.push([sample, ts === null ? Number.NaN : ts]);
    }
    pairs.sort((left, right) => left[1] - right[1]);
    const ordered = new Array(pairs.length);
    for (let index = 0; index < pairs.length; index += 1) {
      ordered[index] = pairs[index][0];
    }
    return ordered;
  }

  function formatHistoryWindowLabel(windowHours) {
    if (!Number.isFinite(Number(windowHours)) || Number(windowHours) <= 0) {
      return "All";
    }
    const numericWindow = Number(windowHours);
    if (numericWindow === 24) {
      return "24h";
    }
    if (numericWindow < 24) {
      return `${numericWindow}h`;
    }
    if (numericWindow === 24 * 365) {
      return "1y";
    }
    if (numericWindow % 24 === 0) {
      return `${numericWindow / 24}d`;
    }
    return `${numericWindow}h`;
  }

  function formatHistoryWindowDescription(windowHours) {
    return Number.isFinite(Number(windowHours)) && Number(windowHours) > 0
      ? formatHistoryWindowLabel(windowHours)
      : "all history";
  }

  function historyWindowCutoffMs(windowHours, referenceTimestampMs = Date.now()) {
    if (!Number.isFinite(Number(windowHours)) || Number(windowHours) <= 0) {
      return null;
    }
    return referenceTimestampMs - Number(windowHours) * 3600000;
  }

  function filterHistorySamplesToWindow(samples, windowHours, referenceTimestampMs = Date.now()) {
    const ordered = sortHistorySamplesAscending(samples);
    const cutoff = historyWindowCutoffMs(windowHours, referenceTimestampMs);
    if (!ordered.length || cutoff === null) {
      return ordered;
    }
    return ordered.filter((sample) => {
      const timestamp = sampleTimestampMs(sample);
      return Number.isFinite(timestamp) && timestamp >= cutoff;
    });
  }

  function sortHistoryEventsDescending(events) {
    return [...(events || [])].sort(
      (left, right) => new Date(right?.observed_at).getTime() - new Date(left?.observed_at).getTime()
    );
  }

  function filterHistoryEventsToWindow(events, windowHours, referenceTimestampMs = Date.now()) {
    const ordered = sortHistoryEventsDescending(events);
    const cutoff = historyWindowCutoffMs(windowHours, referenceTimestampMs);
    if (!ordered.length || cutoff === null) {
      return ordered;
    }
    return ordered.filter((event) => {
      const timestamp = new Date(event?.observed_at).getTime();
      return Number.isFinite(timestamp) && timestamp >= cutoff;
    });
  }

  function collectHistoryTimestamps(payload) {
    const timestamps = [];
    (payload?.events || []).forEach((event) => {
      if (event?.observed_at) {
        timestamps.push(event.observed_at);
      }
    });
    Object.values(payload?.metrics || {}).forEach((samples) => {
      (samples || []).forEach((sample) => {
        if (sample?.observed_at) {
          timestamps.push(sample.observed_at);
        }
      });
    });
    return timestamps;
  }

  function isHistoryCounterScaleDiscontinuity(metricName, previousValue, currentValue) {
    if (metricName !== "bytes_read" && metricName !== "bytes_written") {
      return false;
    }
    if (!Number.isFinite(previousValue) || !Number.isFinite(currentValue) || previousValue <= 0 || currentValue < previousValue) {
      return false;
    }
    return previousValue <= 1024 ** 3 && (currentValue / previousValue) >= 1024;
  }

  function hasHistoryCounterScaleDiscontinuity(metricName, samples, windowHours = null, referenceTimestampMs = Date.now()) {
    const ordered = filterHistorySamplesToWindow(samples, windowHours, referenceTimestampMs);
    if (ordered.length < 2) {
      return false;
    }

    for (let index = 1; index < ordered.length; index += 1) {
      const previousValue = Number(ordered[index - 1]?.value);
      const currentValue = Number(ordered[index]?.value);
      if (isHistoryCounterScaleDiscontinuity(metricName, previousValue, currentValue)) {
        return true;
      }
    }
    return false;
  }

  function summarizeHistoryCounterChanges(metricName, samples, windowHours = null, referenceTimestampMs = Date.now()) {
    const ordered = filterHistorySamplesToWindow(samples, windowHours, referenceTimestampMs);
    if (ordered.length < 2) {
      return null;
    }

    let totalDelta = 0;
    let totalHours = 0;
    let segmentCount = 0;
    for (let index = 1; index < ordered.length; index += 1) {
      const previous = ordered[index - 1];
      const current = ordered[index];
      const previousValue = Number(previous?.value);
      const currentValue = Number(current?.value);
      const previousTimestamp = sampleTimestampMs(previous);
      const currentTimestamp = sampleTimestampMs(current);
      if (
        !Number.isFinite(previousValue)
        || !Number.isFinite(currentValue)
        || currentValue < previousValue
        || isHistoryCounterScaleDiscontinuity(metricName, previousValue, currentValue)
        || !Number.isFinite(previousTimestamp)
        || !Number.isFinite(currentTimestamp)
        || currentTimestamp <= previousTimestamp
      ) {
        continue;
      }
      totalDelta += currentValue - previousValue;
      totalHours += (currentTimestamp - previousTimestamp) / 3600000;
      segmentCount += 1;
    }

    if (!segmentCount) {
      return null;
    }

    return {
      totalDelta,
      totalHours,
      segmentCount,
    };
  }

  function computeHistoryCounterAverage(metricName, samples, windowHours = null, referenceTimestampMs = Date.now()) {
    const summary = summarizeHistoryCounterChanges(metricName, samples, windowHours, referenceTimestampMs);
    if (!summary || !(summary.totalHours > 0) || summary.totalDelta <= 0) {
      return null;
    }

    return summary.totalDelta / summary.totalHours;
  }

  function formatHistoryWindowDelta(metricName, samples, windowHours = null, prefix = "Delta", referenceTimestampMs = Date.now()) {
    const summary = summarizeHistoryCounterChanges(metricName, samples, windowHours, referenceTimestampMs);
    if (!summary || summary.totalDelta < 0) {
      return null;
    }

    const windowLabel = Number.isFinite(Number(windowHours)) && Number(windowHours) > 0
      ? formatHistoryWindowLabel(windowHours)
      : "";
    const prefixLabel = `${prefix}${windowLabel ? ` ${windowLabel}` : ""}`;
    if (metricName === "bytes_written" || metricName === "bytes_read") {
      if (summary.totalDelta === 0) {
        return `${prefixLabel} +0 B`;
      }
      const formatted = formatMetricBytes(summary.totalDelta);
      return formatted ? `${prefixLabel} +${formatted}` : null;
    }
    return null;
  }

  function formatHistoryAverage(metricName, samples, windowHours = null, prefix = "Rate", referenceTimestampMs = Date.now()) {
    const ratePerHour = computeHistoryCounterAverage(metricName, samples, windowHours, referenceTimestampMs);
    if (!Number.isFinite(ratePerHour) || ratePerHour <= 0) {
      return null;
    }
    if (metricName === "bytes_written" || metricName === "bytes_read") {
      const formatted = formatMetricBytes(ratePerHour);
      if (!formatted) {
        return null;
      }
      const windowLabel = Number.isFinite(Number(windowHours)) && Number(windowHours) > 0
        ? formatHistoryWindowLabel(windowHours)
        : "";
      return `${prefix}${windowLabel ? ` ${windowLabel}` : ""} +${formatted}/hr`;
    }
    return null;
  }

  function formatHistoryRateValue(value) {
    const numericValue = nullableMetricNumber(value);
    if (numericValue === null) {
      return "n/a";
    }
    if (numericValue === 0) {
      return "0 B/hr";
    }
    const formatted = formatMetricBytes(numericValue);
    return formatted ? `${formatted}/hr` : "n/a";
  }

  function historyMetricCard(label, metricName, payload, windowHours, referenceTimestampMs = Date.now()) {
    const allSamples = payload?.metrics?.[metricName] || [];
    const filteredSamples = filterHistorySamplesToWindow(allSamples, windowHours, referenceTimestampMs);
    const latestValue = filteredSamples.length ? filteredSamples[filteredSamples.length - 1].value : null;
    const sampleCount = filteredSamples.length;
    const totalCount = payload?.sample_counts?.[metricName] ?? allSamples.length;
    const noteParts = [];
    if (sampleCount > 0) {
      if (windowHours === null) {
        noteParts.push(`${sampleCount} stored sample${sampleCount === 1 ? "" : "s"}`);
      } else {
        noteParts.push(`${sampleCount} sample${sampleCount === 1 ? "" : "s"} in ${formatHistoryWindowLabel(windowHours)}`);
      }
    } else if (windowHours === null) {
      noteParts.push("No stored samples yet");
    } else {
      noteParts.push(`No samples in ${formatHistoryWindowLabel(windowHours)}`);
    }
    if (windowHours !== null && totalCount > sampleCount) {
      noteParts.push(`${totalCount} total stored`);
    }
    const windowDeltaLabel = formatHistoryWindowDelta(metricName, allSamples, windowHours, "Delta", referenceTimestampMs);
    if (windowDeltaLabel) {
      noteParts.push(windowDeltaLabel);
    }
    const averageLabel = formatHistoryAverage(metricName, allSamples, windowHours, "Rate", referenceTimestampMs);
    if (averageLabel) {
      noteParts.push(averageLabel);
    }
    return `
      <div class="history-metric-card">
        <div class="history-metric-label">${escapeHtml(label)}</div>
        <div class="history-metric-value">${escapeHtml(formatHistoryMetricValue(metricName, latestValue))}</div>
        <div class="history-metric-note">${escapeHtml(noteParts.join(" | "))}</div>
      </div>
    `;
  }

  function buildHistorySummary(payload, windowHours, referenceTimestampMs = Date.now()) {
    const allTimestamps = collectHistoryTimestamps(payload);
    if (!allTimestamps.length) {
      return "No slot-specific history collected yet.";
    }
    const windowLabel = formatHistoryWindowDescription(windowHours);
    const cutoff = historyWindowCutoffMs(windowHours, referenceTimestampMs);
    const filteredTimestamps = cutoff === null
      ? [...allTimestamps]
      : allTimestamps.filter((timestamp) => {
        const numericTimestamp = new Date(timestamp).getTime();
        return Number.isFinite(numericTimestamp) && numericTimestamp >= cutoff;
      });
    filteredTimestamps.sort((left, right) => new Date(right).getTime() - new Date(left).getTime());
    if (filteredTimestamps.length) {
      return `Showing ${windowLabel} • Latest point ${formatTimestamp(filteredTimestamps[0])}`;
    }

    allTimestamps.sort((left, right) => new Date(right).getTime() - new Date(left).getTime());
    return `No history points in ${windowLabel}. Latest stored point ${formatTimestamp(allTimestamps[0])}`;
  }

  function buildHistoryChartScale(sampleGroups) {
    let minTimestamp = Infinity;
    let maxTimestamp = -Infinity;
    let minValue = Infinity;
    let maxValue = -Infinity;
    let count = 0;

    const visitSample = (sample) => {
      const value = nullableMetricNumber(sample?.value);
      if (!Number.isFinite(value)) {
        return;
      }
      const timestamp = sampleTimestampMs(sample);
      if (timestamp === null) {
        return;
      }
      if (timestamp < minTimestamp) minTimestamp = timestamp;
      if (timestamp > maxTimestamp) maxTimestamp = timestamp;
      if (value < minValue) minValue = value;
      if (value > maxValue) maxValue = value;
      count += 1;
    };

    for (let g = 0; g < sampleGroups.length; g += 1) {
      const group = sampleGroups[g];
      if (Array.isArray(group)) {
        for (let i = 0; i < group.length; i += 1) {
          visitSample(group[i]);
        }
      } else if (group) {
        visitSample(group);
      }
    }
    if (!count) {
      return null;
    }

    return {
      minTimestamp,
      maxTimestamp,
      minValue,
      maxValue,
    };
  }

  function buildHistoryRateSamples(metricName, samples) {
    const ordered = sortHistorySamplesAscending(samples);
    if (ordered.length < 2) {
      return [];
    }

    const rateSamples = [];
    for (let index = 1; index < ordered.length; index += 1) {
      const previous = ordered[index - 1];
      const current = ordered[index];
      const previousValue = Number(previous?.value);
      const currentValue = Number(current?.value);
      const previousTimestamp = sampleTimestampMs(previous);
      const currentTimestamp = sampleTimestampMs(current);
      if (
        !Number.isFinite(previousValue)
        || !Number.isFinite(currentValue)
        || currentValue < previousValue
        || isHistoryCounterScaleDiscontinuity(metricName, previousValue, currentValue)
        || !Number.isFinite(previousTimestamp)
        || !Number.isFinite(currentTimestamp)
        || currentTimestamp <= previousTimestamp
      ) {
        continue;
      }
      const elapsedHours = (currentTimestamp - previousTimestamp) / 3600000;
      rateSamples.push({
        ...current,
        value: elapsedHours > 0 ? (currentValue - previousValue) / elapsedHours : 0,
      });
    }
    return rateSamples;
  }

  function buildHistoryChartPoints(samples, scale, width, height, padding) {
    const innerWidth = width - padding * 2;
    const innerHeight = height - padding * 2;
    const timeRange = scale.maxTimestamp - scale.minTimestamp;
    const valueRange = scale.maxValue - scale.minValue;
    return samples.map((sample) => {
      const timestamp = sampleTimestampMs(sample);
      const x = samples.length === 1 || !(timeRange > 0)
        ? width / 2
        : padding + ((timestamp - scale.minTimestamp) / timeRange) * innerWidth;
      const numericValue = Number(sample.value);
      const scaled = valueRange > 0 ? (numericValue - scale.minValue) / valueRange : 0.5;
      const y = padding + innerHeight - scaled * innerHeight;
      return [x, y];
    });
  }

  function escapeSvgTitle(value) {
    return escapeHtml(String(value)).replaceAll("\n", "&#10;");
  }

  function buildHistoryPointHoverMarkup(pointPairs, samples, className, buildTitle) {
    return pointPairs
      .map(([x, y], index) => {
        const title = buildTitle(samples[index], index);
        return `
          <circle class="${escapeHtml(className)}" cx="${x.toFixed(2)}" cy="${y.toFixed(2)}" r="3.25"></circle>
          <circle class="history-hit-dot" cx="${x.toFixed(2)}" cy="${y.toFixed(2)}" r="7">
            <title>${escapeSvgTitle(title)}</title>
          </circle>
        `;
      })
      .join("");
  }

  function normalizePersistedHistoryWindowHours(value, fallbackValue) {
    if (value === null || value === "all") {
      return null;
    }
    const numericValue = Number(value);
    return Number.isFinite(numericValue) && numericValue > 0
      ? numericValue
      : fallbackValue;
  }

  return {
    historyEventTypeLabel,
    formatHistoryScalar,
    formatHistoryMetricValue,
    sampleTimestampMs,
    sortHistorySamplesAscending,
    formatHistoryWindowLabel,
    formatHistoryWindowDescription,
    historyWindowCutoffMs,
    filterHistorySamplesToWindow,
    sortHistoryEventsDescending,
    filterHistoryEventsToWindow,
    collectHistoryTimestamps,
    isHistoryCounterScaleDiscontinuity,
    hasHistoryCounterScaleDiscontinuity,
    summarizeHistoryCounterChanges,
    computeHistoryCounterAverage,
    formatHistoryWindowDelta,
    formatHistoryAverage,
    formatHistoryRateValue,
    historyMetricCard,
    buildHistorySummary,
    buildHistoryChartScale,
    buildHistoryRateSamples,
    buildHistoryChartPoints,
    escapeSvgTitle,
    buildHistoryPointHoverMarkup,
    normalizePersistedHistoryWindowHours,
  };
});
