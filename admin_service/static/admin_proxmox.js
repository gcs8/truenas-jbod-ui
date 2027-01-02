// The Proxmox parts of System Setup that need only the form fields (#1973).
window.AdminProxmox = {
  // The app reads Proxmox over HTTPS on port 8006. Write that in the box, so the same certificate is shown and pinned.
  completeAddress(elements, platform) {
    const host = elements.setupTruenasHost?.value.trim();
    if (!host || platform !== "proxmox") return;
    const url = /^[a-z][a-z0-9+.-]*:\/\//i.test(host) ? host : "https://" + host;
    elements.setupTruenasHost.value = /^https:\/\/([^/?#:[\]]+|\[[^\]]*\])\/?$/i.test(url) ? `${url.replace(/\/$/, "")}:8006` : url;
  },

  // The first field that Save can't accept, with its message.
  invalidField(elements, payload) {
    if (!/^https:/i.test(payload.truenas_host)) return [elements.setupTruenasHost, "Enter an HTTPS address."];
    if (!/^[\w.-]+@[\w.-]+![\w.-]+$/.test(payload.token_id)) return [elements.setupProxmoxToken, "Enter the token ID as user@realm!token."];
    if (!/^[0-9a-f]{64}$/i.test(payload.tls_leaf_sha256.replace(/:/g, ""))) {
      return [elements.setupProxmoxPin, "Press Pin this certificate, or paste the SHA-256 fingerprint of the certificate."];
    }
    return null;
  },

  // The saved token file belongs to one address, token ID and fingerprint.
  tokenChanged(elements, system, apiEndpointIdentity) {
    const endpoint = (value) => {
      const text = String(value || "").trim();
      return apiEndpointIdentity(/^https:\/\/([^/?#:[\]]+|\[[^\]]*\]):?\/?$/i.test(text) ? `${text.replace(/:?\/?$/, "")}:8006` : text);
    };
    return endpoint(elements.setupTruenasHost?.value) !== endpoint(system.truenas_host)
      || elements.setupProxmoxToken?.value.trim() !== system.token_id
      || elements.setupProxmoxPin?.value.trim().replace(/:/g, "").toLowerCase() !== system.tls_leaf_sha256;
  },
};
