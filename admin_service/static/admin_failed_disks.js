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
    const saved = disks.length + more;
    result.textContent = !history ? "There is no History database yet." : [
      `${saved || "No"} failed ${saved > 1 ? "disks are" : "disk is"} saved in History's database.`,
      more ? `This list shows ${disks.length} of them.` : "",
      !Number.isInteger(counted) || counted < 0 ? "How many History's last collection counted is not known."
        : counted !== saved ? `History's last collection counted ${counted}. The next collection updates that number.` : "",
    ].filter(Boolean).join(" ");
  } catch (error) {
    result.textContent = `Failed disks: not read. ${error.message || error}`;
  }
};
