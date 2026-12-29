// Both live pages. Count visible ticks, not elapsed wall time after sleep.
// Dispatch immediately (especially lights), but give queued requests a full
// budget as earlier requests free connections. SMART owns its own deadlines.
(() => {
  const pending = new Set();
  let clock;
  function tick() {
    if (document.hidden) return;
    let slots = 4;
    for (const request of pending) {
      if (!slots--) break;
      if (--request.seconds === 0) request.stop(new DOMException("No answer from the server.", "TimeoutError"));
    }
  }

  globalThis.fetchPage = async (url, options, { write = false, download = false, isCurrent } = {}) => {
    const change = write || /[?&]force=true(?:&|$)/.test(url);
    const caller = options.signal;
    const controller = new AbortController();
    let reject;
    const stopped = new Promise((_, fail) => { reject = fail; });
    const stop = error => { reject(error); controller.abort(error); };
    // Keep a cancelled download locked until its reader settles or times out.
    const cancel = () => download ? controller.abort(caller.reason) : stop(caller.reason);
    if (caller?.aborted) throw caller.reason;
    caller?.addEventListener("abort", cancel, { once: true });
    // A refresh can join a 300 s worker before collecting sources. An
    // offline copy can also read several shelves and batches of History.
    const seconds = url.includes("/export/enclosure-snapshot") ? 3600 : change ? 900 : 600;
    const request = { seconds, stop };
    if (!caller || !/\/slots\/(?:\d+\/smart|smart-batch)(?:\?|$)/.test(url)) {
      if (!pending.size) clock = setInterval(tick, 1000);
      pending.add(request);
    }
    try {
      const read = async () => {
        const response = await fetch(url, { ...options, signal: controller.signal });
        if (controller.signal.aborted) throw controller.signal.reason;
        if (isCurrent && !isCurrent()) return { response };
        if (change && [408, 504].includes(response.status)) throw new DOMException("", "TimeoutError");
        let body;
        try {
          body = await (download && response.ok ? response.blob() : response.json());
        } catch (error) {
          if (response.ok) throw error;
        }
        return { response, body };
      };
      return await Promise.race([stopped, read()]);
    } catch (error) {
      if (!change || caller?.aborted || error.name === "AbortError") throw error;
      const item = url.includes("/mapping") ? "the bay assignments" : url.includes("/aliases") ? "the saved name"
        : url.includes("/dismiss") ? "the notice" : url.includes("/disk-inventory-sync") ? "TrueNAS" : "the refresh time";
      throw Object.assign(new Error(`No answer from the server. Result unknown. Check ${item} before trying again.`), { unknown: true });
    } finally {
      caller?.removeEventListener("abort", cancel);
      if (pending.delete(request) && !pending.size) clearInterval(clock);
    }
  };
})();
