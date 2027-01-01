# Proxmox VE cluster inventory

Add one **Proxmox VE cluster** in System Setup, or copy the commented `proxmox`
entry from `config/config.example.yaml`. Without that system entry the app does
not start a Proxmox collector. Choose a cluster API endpoint, not one system
entry per member. Without a port, Admin uses 8006.
**Pin this certificate** fills in the fingerprint. You can also paste it, with or
without colons, in capitals or lowercase.

Use a privilege-separated read-only API token. The ID is `user@realm!token`.
Enter its secret in Admin. Admin saves it as a file in `config/ssh`, next to the
SSH keys, and the other services already read that folder at `/run/ssh`. The
secret is not written to `config.yaml`, and only encrypted full backups that
include the SSH keys contain it. After a change
of address, token ID or certificate, enter the secret again. The old secret stays
as an unused file in `config/ssh` and in full backups with secrets: if it must
stop working, revoke the token in Proxmox, then delete the file by hand.

You can also leave the secret out and mount it as a file yourself, read-only in
each service that collects inventory. Admin names the path after you save. It is
`/run/secrets/proxmox-v1-<binding sha256>`, where the
suffix is the lowercase SHA-256 hex digest of this compact ASCII JSON array:

```text
["proxmox-token-binding-v1","<normalized endpoint>","<token ID>","<leaf pin>"]
```

The normalized endpoint contains only scheme, host and effective port: the
scheme and host are lowercase, all trailing DNS dots are removed, IPv6 hosts
stay bracketed, and an omitted port becomes `8006`. For example,
`https://PVE.EXAMPLE.TEST/` becomes `https://pve.example.test:8006`. Admin derives this value; for a YAML deployment, calculate the
literal with the same shipping helper:

```bash
python -c 'from app.config import proxmox_token_secret_path as p; print(p("https://pve.example.test:8006", "viewer@pve!inventory", "<SHA-256 fingerprint>"))'
```

The app requires the configured file to match that endpoint/token/pin binding,
rejects duplicate paths across configured systems, and rechecks the binding
before reading the file. The app checks the certificate chain and server name,
then the leaf fingerprint on the same connection, before sending the token. Use
the existing PEM trust and TLS name fields for a private CA. For a mounted file, on
endpoint, token ID, or certificate rotation, calculate and mount the new path before changing
the config. Redirects are not followed, even to the same origin.

Grant only the audit privileges needed for the inventory the token should
see. User and token grants intersect. Disk and SMART reads can require
`Sys.Audit` at `/`; storage definitions are filtered by the caller's storage
permissions. Do not grant mutation or guest permissions to fill a gap.

| GET (under `/api2/json`) | What the view uses |
| --- | --- |
| `/cluster/resources` | Visible member names and cached status. VM and storage resource rows are not saved. |
| `/nodes/{node}/status` | Reported uptime. |
| `/nodes/{node}/disks/list?skipsmart=1` | Whole local devices, size, serial, model and WWN where reported. No bay or health is inferred from the list. |
| `/nodes/{node}/disks/smart?disk=…&healthonly=1` | Health for an admitted member device; no attributes, self-test or health read on a SAN path. |
| `/storage` | Configured storage names and types. A definition is not proof of availability or backing. |

The Proxmox API SMART health read may wake idle disks, so choose a refresh interval
that fits your disk standby policy. Selections and forced refreshes within 30 seconds
of a completed cluster read reuse that read and its original timestamp. If the
read was invalidated, the server returns a retryable busy response instead.

The member selector shows disks in a virtual list, not a shelf or HA pair.
Device names are member-local. Missing, denied and unread health are not a
pass. An unread member does not remove a readable peer. Only qualified whole
SCSI-disk and NVMe namespace paths with local transport evidence are shown;
older disk lists without a transport or a qualifying ATA link may be partial.
Storage status and content routes are forbidden because the backend may
activate a plugin even on GET.

This first slice is tested against synthetic API responses, not certified
against a live PVE release or plugin matrix. SAN LUNs, paths and guest backing
are not collected. A future SAN reader can report HTTP 501 as unsupported;
that is not a count of zero paths. No SSH, BMC, locator, SES or manual bay
mapping is available. Refs #1612.
