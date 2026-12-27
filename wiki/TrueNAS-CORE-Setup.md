# TrueNAS CORE setup

Start with the middleware API. Add SSH only when you need stronger slot
correlation, SAS details, topology diagnostics, or LED control.

## 1. Connect through the API

Create a read-only or appropriately scoped API key in TrueNAS. Enter the base
host URL without `/api/v2.0`:

```text
https://truenas.example.local
```

An API-only system needs this shape:

```yaml
systems:
  - id: truenas-core-a
    label: TrueNAS CORE A
    default_profile_id: supermicro-cse-946-top-60
    truenas:
      host: https://truenas.example.test
      api_key: ""
      platform: core
      verify_ssl: false
    ssh:
      enabled: false
```

Supply the API key through the setup UI or the documented secret setting. Open
the main UI and confirm that disks and pools load before adding SSH.

Leave `api_dialect` at its `ddp` default on CORE. CORE serves only the legacy
`/websocket` middleware endpoint, so the JSON-RPC 2.0 dialect described in
[[TrueNAS SCALE Setup|TrueNAS-SCALE-Setup]] does not apply here.

### Middleware call limit

The app keeps at most `max_concurrent_calls` middleware calls in flight against
one appliance (environment: `TRUENAS_MAX_CONCURRENT_CALLS`). Inventory
refreshes, SMART grids, slot drawers, LED actions and QA runs all share that one
budget. The CORE default is 4. The CORE 13 middleware admits 10 calls per
connection, and its own internal alert checks run in the same process. During
heavy read bursts those checks can time out and email a transient
`Failed to check for alert` message, so the default leaves most of that
capacity to the appliance. Valid values are 1 to 10.

The limit is the total for the whole app. The main UI, history and Admin
services run as separate processes, and Compose gives each a fixed share of it
through `APP_SERVICE_ROLE`, so together they never go over it:

| `max_concurrent_calls` | Main UI | History | Admin |
| --- | --- | --- | --- |
| 1, 2 or 3 | 1 | 1 | 1 |
| 4 (CORE default) | 2 | 1 | 1 |
| 5 | 3 | 1 | 1 |
| 6 | 4 | 1 | 1 |
| 7 | 5 | 1 | 1 |
| 8 (SCALE default) | 4 | 2 | 2 |
| 9 | 5 | 2 | 2 |
| 10 | 6 | 2 | 2 |

History and Admin each get a quarter of the total, at least 1, and the main UI
gets the rest. No service gets 0, so below 3 the services together can make up
to 3 calls. History reads inventory through the main UI rather than calling the
appliance, so its share stays unused. A single process started without
`APP_SERVICE_ROLE`, such as a source checkout run by hand, keeps the whole
limit. Each service's share and its peak calls in flight appear in the
`truenas_jbod_ui_truenas_middleware_*` metrics described in
[[Operations, logging, and metrics|Operations-Logging-and-Metrics]].

When the middleware answers that it is busy, or a whole inventory read times
out, the app backs off. It waits 2 seconds, doubling on each further busy
reply up to 60 seconds, with random jitter. While backing off, the API source
shows as busy instead of unreachable, and the app sends no calls.

Each connection waits briefly for its login to answer before it closes. CORE 13
keeps the API session of a login that finishes after its connection closed; on
CORE those sessions are cleared only by a middleware restart.

This first connection does not verify the appliance certificate. After the UI
works, [[Advanced Configuration|Advanced-Configuration]] explains how to enable
verification with the system trust store or a private CA bundle.

## 2. Add optional SSH enrichment

Use a dedicated non-root account such as `jbodmap`, SSH key authentication, and
command-limited sudo. Keep strict host-key checking enabled.

The standing command list below adds pool, SES, multipath, HBA, PCI, and recent
MPR/CAM event data. Preserve the commands exactly when you use this example.

```yaml
ssh:
  enabled: true
  host: truenas.example.local
  port: 22
  user: jbodmap
  key_path: /run/ssh/id_truenas
  strict_host_key_checking: true
  commands:
    - /sbin/glabel status
    - /usr/local/sbin/zpool status -gP
    - /usr/local/sbin/zpool status -LP
    - gmultipath list
    - sudo -n /usr/sbin/sesutil map
    - sudo -n /usr/sbin/sesutil show
    - sudo -n /usr/sbin/mprutil show adapters
    - sudo -n /usr/sbin/mprutil show adapter
    - sudo -n /usr/sbin/mprutil show devices
    - sudo -n /usr/sbin/mprutil show enclosures
    - sudo -n /usr/sbin/mprutil show expanders
    - sudo -n /usr/sbin/mprutil show iocfacts
    - /usr/sbin/pciconf -lv
    - sysctl -a 2>/dev/null | egrep '^dev\.mpr\.[0-9]+\.%(location|parent):' || true
    - sudo -n /usr/local/sbin/dmidecode -t slot
    - messages=$({ tail -n 4000 /var/log/messages 2>/dev/null || sudo -n /usr/bin/tail -n 4000 /var/log/messages 2>/dev/null || true; } | egrep '(mpr[0-9]+:|\(da[0-9]+:mpr[0-9]+:)' || true); if [ -n "$messages" ]; then printf '%s\n' "$messages" | tail -n 400; else dmesg -a | egrep '(mpr[0-9]+:|\(da[0-9]+:mpr[0-9]+:)' | tail -n 400; fi
```

For dual-path SAS systems, you can also add:

```yaml
    - sudo -n /sbin/camcontrol devlist -v
```

The admin's one-time bootstrap can create the service account. Fill in **Home
directory** with a folder on a pool, for example `/mnt/tank/home/jbodmap`, and
bootstrap creates the account through the TrueNAS middleware (`user.create`:
shell `sh`, no password, no SMB, the app's SSH key), then applies the grants.
Leave it blank to use an account you made yourself in Accounts > Users (home
under `/mnt`, shell `sh`, Disable Password on, the app's public key). An existing
account keeps its home. If the account is missing and Home directory is blank,
bootstrap stops before any change.

Use the complete generated CORE policy in
[[SSH Setup and Sudo|SSH-Setup-and-Sudo]]. It includes the bounded bootstrap
rules, per-HBA forms, the `/usr/local/sbin/smartctl` reads, and disk-sync polling.
Do not replace its anchored SMART arguments with wildcards. The SMART regular
expressions require sudo 1.9.10 or newer. On older hosts, enumerate exact
per-device commands.

### NVMe SMART

CORE looks up the controller for each `nvd` disk when the app asks for SMART.
If the API returns the reading, no SSH permission is needed. If that call
fails, the app can use SSH to run `nvmecontrol nsid nvdN` and then `smartctl`
on the controller it names. The disk and controller numbers can differ.
Namespaces on one controller share its health and percentage used. The app
shows neither if either serial number is missing or the two differ.

For an older SSH account, **Check setup** in Admin reports whether the
`/sbin/nvmecontrol ^nsid nvd[0-9]+$` rule is installed. To add it, run
**Set up the user** again with sudo rules enabled. No write access is needed.

## 3. Configure the enriched system

```yaml
systems:
  - id: truenas-core-a
    label: TrueNAS CORE A
    default_profile_id: supermicro-cse-946-top-60
    truenas:
      host: https://truenas.example.local
      api_key: ""
      platform: core
      verify_ssl: true
      enclosure_filter: ""
    ssh:
      enabled: true
      host: truenas.example.local
      user: jbodmap
      key_path: /run/ssh/id_truenas
      sudo_password: ""
      strict_host_key_checking: true
      commands:
        - /sbin/glabel status
        - /usr/local/sbin/zpool status -gP
        - /usr/local/sbin/zpool status -LP
        - gmultipath list
        - sudo -n /usr/sbin/sesutil map
        - sudo -n /usr/sbin/sesutil show
        - sudo -n /sbin/camcontrol devlist -v
        - sudo -n /usr/sbin/mprutil show adapters
        - sudo -n /usr/sbin/mprutil show adapter
        - sudo -n /usr/sbin/mprutil show devices
        - sudo -n /usr/sbin/mprutil show enclosures
        - sudo -n /usr/sbin/mprutil show expanders
        - sudo -n /usr/sbin/mprutil show iocfacts
        - /usr/sbin/pciconf -lv
        - sysctl -a 2>/dev/null | egrep '^dev\.mpr\.[0-9]+\.%(location|parent):' || true
        - sudo -n /usr/local/sbin/dmidecode -t slot
        - messages=$({ tail -n 4000 /var/log/messages 2>/dev/null || sudo -n /usr/bin/tail -n 4000 /var/log/messages 2>/dev/null || true; } | egrep '(mpr[0-9]+:|\(da[0-9]+:mpr[0-9]+:)' || true); if [ -n "$messages" ]; then printf '%s\n' "$messages" | tail -n 400; else dmesg -a | egrep '(mpr[0-9]+:|\(da[0-9]+:mpr[0-9]+:)' | tail -n 400; fi
```

## Optional SAS topology

The app discovers every adapter unit returned by `mprutil show adapters` and
runs the per-unit read commands. For example, adapter unit 10 uses:

```bash
sudo -n /usr/sbin/mprutil -u 10 show adapter
sudo -n /usr/sbin/mprutil -u 10 show devices
sudo -n /usr/sbin/mprutil -u 10 show enclosures
sudo -n /usr/sbin/mprutil -u 10 show expanders
sudo -n /usr/sbin/mprutil -u 10 show iocfacts
```

`pciconf`, filtered `sysctl`, and `dmidecode` add PCI and motherboard slot
labels. The event probe reads filtered `/var/log/messages` when permitted and
falls back to ordered `dmesg` output. Neither source is a persistent hardware
counter.

## Expander PHY error counters

When the service account may run it, the app reads each SAS expander's PHY
error log (invalid DWORD, running disparity, loss of DWORD sync and PHY reset
problem counts) with one read-only `camcontrol smpcmd` request per PHY, sent
through a disk's pass device behind that expander. It finds the expanders from
the `mprutil` and `camcontrol devlist -v` reads above, so no other command is
needed. One anchored sudo rule for `/sbin/camcontrol smpcmd` covers every pass
device and PHY 00h-FEh; every other request byte, the request and response
lengths and the arguments are fixed, so it cannot reset a PHY, clear a counter
or send another SMP function. The admin sudoers preview shows the exact rule.

The admin bootstrap grants it by default with the other read commands. Without
it, Storage Fabric shows "Expander counters not available (permission not
granted)" and asks sudo again only every six hours, after an app restart, or
with one sudo call when you press Refresh. After adding the grant, press
Refresh once. A PHY the app could not read shows as unknown, never as zero.

Each expander's counters are read at most once every 15 minutes, whether or
not you press Refresh. They are cumulative error counts, so in between Storage
Fabric shows the last reading with its time ("read at ..." in UTC); pressing
Refresh again does not start a new read. One refresh reads at most eight
expanders and 512 PHYs, the permission check included. Each SSH command reads
at most four PHYs, and an expander's commands run one after another: the first
one that gets no answer (each call is stopped after about 3 seconds) or runs
past the SSH timeout ends that expander's read for this refresh, so a hung
expander costs about one timeout. Storage Fabric then shows "read stopped at
PHY N (no answer)" next to the PHYs read before it, or "the expander did not
answer" when none were; the unread PHYs show as unknown, and the next try waits
for the 15 minutes. Counter reads stop sending new commands about a minute
into a refresh, so slow expanders cannot hold up the rest of the inventory;
what was read is shown and the remaining PHYs say "read stopped at PHY N
(refresh time budget)". If the first expander does not answer the permission
check, the next refresh checks with another expander. An answer that is larger than four PHYs can print, or that
names another expander or PHY, is discarded and shown as an error. The app keeps
only the decoded readings between refreshes, for at most 64 expanders and
4,096 PHYs, dropping the least recently read first. A larger fabric is
read in turn, least recently read first, and an expander waiting for its turn
shows "not read this refresh (read budget...)" rather than a missing route. A disk whose `mprutil` parent and
expander PHY tables disagree is never used as a route, so counters are not
attributed to the wrong expander while the topology is changing.

## Optional identify LED control

CORE can use these `sesutil` forms when the host and enclosure support them:

```bash
sudo -n /usr/sbin/sesutil locate -u /dev/sesX <slot> on
sudo -n /usr/sbin/sesutil locate -u /dev/sesX <slot> off
```

Grant only the required commands. If API SMART data is sparse or slot fields are
missing, check the SSH source status before changing the profile.
