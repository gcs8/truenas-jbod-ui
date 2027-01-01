// The failed disks that History remembers (#2104). This list only shows them.
window.setupFailedDisks = async function setupFailedDisks({ fetchJson, formatLocalTimestamp }) {
  const list = document.getElementById("failed-disks-list");
  const result = document.getElementById("failed-disks-result");

  function element(tag, className, text) {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
  }

  function row({ serial, model, places, read_at: readAt }) {
    const where = places.map(({ system, enclosure, bay }) => [system, enclosure, `bay ${bay}`].filter(Boolean).join(" / "));
    const item = element("li", "failed-disk", "");
    item.append(
      element("strong", "", [serial || "Serial number not reported", model].filter(Boolean).join(", ")),
      element("span", "subtle action-note", `Last seen in ${where.join("; ")}. Read as failed on ${formatLocalTimestamp(readAt)}.`),
    );
    return item;
  }

  try {
    const { history, disks, more, counted } = await fetchJson("/api/admin/history/failed-disks");
    if (!Array.isArray(disks)) throw new Error("Invalid answer. Reload the page.");
    list.replaceChildren(...disks.map(row));
    const unnamed = more ? 0 : counted - disks.length;
    if (!history) result.textContent = "There is no History database yet.";
    else if (more) result.textContent = `${more} more ${more === 1 ? "is" : "are"} not listed.`;
    else if (unnamed > 0) {
      result.textContent = `History's last collection counted ${unnamed} more. `
        + "A disk without a serial number or another identifier can't be listed.";
    } else if (disks.length) result.textContent = "";
    else if (counted === null) result.textContent = "No failed disk is saved. The result of History's last collection is not known.";
    else result.textContent = "History remembers no failed disk.";
  } catch (error) {
    result.textContent = `Failed disks: not read. ${error.message || error}`;
  }
};
