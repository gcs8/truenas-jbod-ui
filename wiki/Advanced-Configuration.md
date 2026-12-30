# Advanced configuration

This page adds optional security, enrichment, and tuning after the default
API-only startup works.

## Read-only displays and managed settings

Both settings are off by default. Recreate the container after a change and
reload open pages.

| Setting | Service | Effect |
| --- | --- | --- |
| `UI_READ_ONLY=true` | Main UI | Refuses every change, also after sign-in, and hides the buttons for them and **Refresh Now**. |
| `ADMIN_CONFIG_SOURCE=managed` | Admin | Refuses to change settings, to restore a backup, and to start, stop, restart or pause containers. |

**Read-only display.** Reading, auto-refresh and History go on as usual. Reads
with `force=true` can still ask the appliance for new data, because History
needs them. Keep the rules of your proxy if it limits those reads.

**Managed settings.** Use this when something else supplies `config.yaml`, for
example a Kubernetes deployment. Make changes there. Checks, **Trust this host
key**, exports that do not pause services, backup jobs and history maintenance
still work, so this is not a read-only Admin: keep its port private. Setting up
the user on the appliance also works, but only if Admin can write to its
settings folder, where it records the result.

Admin does not guess that settings are managed. If it cannot write to its
settings folder, it says so at the top of the page and in the answer to a save
that fails. Check the mount, owner and permissions of that folder.

## Optional authentication

The default setup has no login. Anyone who can reach the published main or
admin port can use the controls available there.

Browser mutation requests must come from the same origin in both modes. Network
mode derives that origin from the requested address, so it needs no extra
setting. Use the explicit public-origin settings when a reverse proxy changes
the address seen by the services.

When no public origin is set, that derived address is trusted for changes only
when it is an IP address, `localhost`, or a name in `ADMIN_ALLOWED_HOSTS`.
Opening the pages by IP needs nothing. If you open them by a DNS name, list it:

```dotenv
ADMIN_ALLOWED_HOSTS=jbod.example.test,nas.example.test
```

Names only, separated by commas, with no scheme or port. One list covers the
main UI and the admin service. It blocks DNS-rebinding pages from making
changes; reads are not affected.

Enable built-in Basic authentication when reachability is broader than the
people who should control the app:

```dotenv
ADMIN_AUTH_MODE=basic
ADMIN_AUTH_USERNAME=operator
ADMIN_AUTH_PASSWORD=replace-with-a-long-random-password
APP_PUBLIC_ORIGIN=https://storage-ui.example.test
ADMIN_PUBLIC_ORIGIN=https://storage-admin.example.test
```

In Basic mode, the same username and password protect all admin pages and the
write controls in the main UI. Main-UI inventory and history reads remain
available without a login. Set each origin to the exact scheme, host, and port
shown in the browser. Basic mode refuses to start the admin service when its
origin is missing or invalid.

**System Setup** in the main UI opens `ADMIN_PUBLIC_ORIGIN` when you opened the
page at the host name in `APP_PUBLIC_ORIGIN`. If your proxy serves Admin under a
path, set the full address, for example
`ADMIN_PUBLIC_URL=https://nas.example.test/admin`.

Each main-UI page starts signed out. The in-page sign-in keeps credentials in
page memory and clears them on reload or sign-out. Basic credentials are only
encoded, not encrypted, so use HTTPS or an encrypted VPN.

An HTTPS reverse proxy protects credentials in transit and can provide another
authentication layer. Firewall rules and network segmentation reduce who can
reach the ports, but reachability still grants access to every enabled control
when built-in or proxy authentication is absent. Do not publish the app ports
directly to the Internet.

## Optional certificate verification

The first-run default accepts a self-signed appliance certificate without
verifying it. To verify the TrueNAS certificate, copy the CA certificate that
signed it into the app's `config/tls` folder:

```bash
mkdir -p config/tls
cp /path/to/truenas-ca.pem config/tls/truenas-ca.pem
chmod 0644 config/tls/truenas-ca.pem
```

Then add these settings to `.env`:

```dotenv
TRUENAS_VERIFY_SSL=true
TRUENAS_TLS_CA_BUNDLE_PATH=/app/config/tls/truenas-ca.pem
TRUENAS_TLS_SERVER_NAME=truenas.example.test
```

Use the DNS name on the certificate for `TRUENAS_TLS_SERVER_NAME`.

For CORE, SCALE and QuantaStor, `truenas.tls_pin_leaf: true` requires every
verified HTTPS connection to match an exact certificate in
`tls_ca_bundle_path` (one to four PEM certificates, 128 KiB total). Manage
pins and HA pairs from Admin (**Show certificate**, then **Pin this
certificate**, **Replace saved certificate**, or **Add for other controller**).
Existing CA-bundle configurations without `tls_pin_leaf` stay unpinned.

## Apply config changes

The main UI applies edits to `config/config.yaml`,
`config/runtime-overrides.yaml` and `config/profiles.yaml` without a restart.
Before each non-static page or API request, it checks whether at least two
seconds have passed since its last check; a saved edit therefore takes effect
when the main UI next handles such a request. A page that is already loading
while the file changes uses either the old settings or the new ones, never a
mix of both.

If an edit is not valid (a YAML syntax error, an unknown platform, a value out
of range), the main UI keeps its previous settings and says so plainly: in the
log, as the `/healthz` reason (`status: degraded`), and as a warning on the
page. The page and `/healthz` only say that the edit was not applied; the
main UI log names the setting, or the line and column of a YAML syntax error.
Fix the file and the warning clears on the next check. If `config.yaml`
disappears after startup (for example during a temporary host-side replacement),
the running main UI treats that as a rejected edit and keeps its last valid
generation rather than installing defaults. A process that starts with no
`config.yaml` still uses the documented first-start defaults.

A few settings are only read when the main UI process starts. Changing them
needs a restart:

| Setting | Why |
| --- | --- |
| `app.public_origin` | Write checks capture it when the app is built |
| `app.debug` | Turns the `/docs` pages on or off when the app is built |
| `app.startup_warm_cache_enabled`, `app.startup_warm_smart_enabled` | Only used at start-up |
| `app.release_check_*` | The release-check task starts with the process |
| `perf.*` | The timing middleware is installed at start-up |
| `paths.*`, `APP_CONFIG_PATH` | Open log files and data stores |
| Sign-in (`ADMIN_AUTH_MODE` and its credentials) and every other `.env` value | Process environment |

When you change one of these, the main UI keeps running with the old value,
logs that a restart is needed and shows it on the page. Admin saves that touch
one show **Saved. The main UI needs a restart to apply this.** with a
**Restart main UI now** button; after a hand edit, restart it yourself:

```bash
docker compose restart enclosure-ui
```

## How .env values are read

The main UI, Admin, History and both backup jobs read a value the same way:

- **On and off:** `true`, `yes`, `on` and `1`, or `false`, `no`, `off` and `0`,
  in capitals or small letters.
- **Spaces** around a value don't count, except in user names and passwords.
- **A blank value** (`KEY=`) means "not set": `config.yaml` or the default
  applies.
- **A wrong value** stops the service. The last line of its log names the
  setting and what it allows. Passwords, keys and tokens are never printed.
  `METRICS_ENABLED`, `LOG_FORMAT`
  and `SCHEDULED_BACKUP_ENABLED` never did that, so they log a warning and
  count as `true`, `text` and `false`.

A blank value means something else in these cases:

| Blank setting | What happens | Why |
| --- | --- | --- |
| A number for Admin, for example `ADMIN_AUTO_STOP_SECONDS` | Admin doesn't start | It could switch off auto-stop without a word |
| `ADMIN_AUTH_MODE`, `HISTORY_REFRESH_AUTH_MODE` | The service doesn't start | A blank must not mean "no sign-in" |
| `HISTORY_PUBLISHED_BIND_ADDRESS` | Counts as open to the network | Docker publishes a blank address on every interface |
| A `_FILE` variable | The service doesn't start | The secret it names can't be read |
| `HISTORY_LONG_TERM_BACKUP_DIR` | No long-term copies | That is how to turn them off |
| `ADMIN_DOCKER_SOCKET_PATH` | Admin doesn't control containers | That is how to turn it off |
| `ADMIN_CONTAINER_UI_NAME`, `ADMIN_CONTAINER_HISTORY_NAME`, `ADMIN_CONTAINER_ADMIN_NAME` | Admin leaves that container alone | That is how to exclude one |
| The same three with `_LIVEZ_URL` instead of `_NAME`, outside Kubernetes | Admin skips that health check | That is how to turn one off |
| `APP_GID`, missing or blank | The backup jobs don't start | Another group couldn't read their status. Compose fills in `10001` |

The published Compose files replace most blank values with the default before
the service sees them.

Two settings also exist in `config.yaml`, which not every service reads.
History has no access to that file because it holds credentials:

| Setting | In `.env` | In `config.yaml` |
| --- | --- | --- |
| Update check | `RELEASE_CHECK_*`: every service | `app.release_check_*`: main UI and Admin |
| Log level | `APP_LOG_LEVEL`: every service | `app.log_level`: main UI |

To stop the update check everywhere, set `RELEASE_CHECK_ENABLED=false` in
`.env`.

## Single-system vs multi-system

The app supports:

- a simple single-system env-driven flow
- a richer multi-system YAML config

If you want the optional history sidecar or the offline snapshot export flow,
use:

- [[History and Snapshot Export|History-and-Snapshot-Export]]

If you want one app instance to manage multiple hosts, use `systems:` in
`config/config.yaml`.

## Multi-system example

```yaml
default_system_id: archive-core

systems:
  - id: archive-core
    label: Archive CORE
    default_profile_id: supermicro-cse-946-top-60
    truenas:
      host: https://archive-core.example.local
      api_key: ""
      platform: core
      verify_ssl: true
    ssh:
      enabled: true
      host: archive-core.example.local
      user: jbodmap
      key_path: /run/ssh/id_truenas
      strict_host_key_checking: true
      commands:
        - /sbin/glabel status
        - /usr/local/sbin/zpool status -gP
        - gmultipath list
        - sudo -n /usr/sbin/sesutil map
        - sudo -n /usr/sbin/sesutil show

  - id: offsite-scale
    label: Offsite SCALE
    enclosure_profiles:
      "500304800000b1ff": supermicro-ssg-6048r-front-24
      "500304800000b2ff": supermicro-ssg-6048r-rear-12
    truenas:
      host: https://offsite-scale.example.local
      api_key: ""
      platform: scale
      verify_ssl: true
    ssh:
      enabled: true
      host: offsite-scale.example.local
      user: jbodmap
      key_path: /run/ssh/id_truenas
      strict_host_key_checking: true
      commands:
        - /usr/sbin/zpool status -gP
        - /usr/bin/lsblk -o NAME,TYPE,SIZE,MODEL,SERIAL,TRAN,HCTL
        - /usr/bin/lsscsi -g
```

## Platform SSH keys

Set `ssh.key_id` at the top level for one system, or in each system's `ssh`
section. Use the platform key name, not a file path:

```yaml
ssh:
  enabled: true
  user: reader
  key_id: reader
```

The UI reads `reader` in `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR`. Admin uses only
`reader.pub` or `reader` in `KEY_LIBRARY_EXTERNAL_DIR`. See [Admin setup](Admin-UI-and-System-Setup.md#kubernetes-and-secret-stores)
for the mount settings. `key_id` wins over `key_path`, including `SSH_KEY_PATH`.
If the named key is missing, correct that system's name or mount. There is no
fallback to another key.

Mount each platform key volume only once in Admin. A second mount can expose
those files outside the directories Admin checks for manual key paths.
Manual SSH key files must be regular files no larger than 64 KiB.

Use regular files for platform keys. The UI rejects symlinks in the key
path, including the mount directory. Copy projected secrets to a private
directory before starting the UI if the secret store uses symlinks.

Loading a direct path in either platform directory selects that name in
memory. A legacy `/run/ssh/NAME` maps only when the platform supplies that
name and no managed key has it. Loading does not rewrite the file. Choosing
a platform key and saving a new binding stores `key_id`. For an advanced
path override outside those directories, omit `key_id` and use `key_path`.

Selecting the managed key at the inherited default path leaves that system on the default without writing an override.

## Moving a single system into systems

A config without a `systems:` list monitors one system, with id `default`,
built from the top-level `truenas` and `ssh` sections and the `TRUENAS_*` and
`SSH_*` variables in `.env`. Saving a system under another id writes a
`systems:` list, and from then on the top-level settings and those variables
no longer apply. So while `default` has a host, a key or password, or SSH
turned on, Admin refuses to add a system or a demo, under any id, until
`default` is in the list. There are two ways to put it there.

**In Admin.** Open `default` in **System Setup** and save it. The save keeps
the settings the form does not show (API dialect, call limit, timeouts, extra
SSH hosts, the known-hosts file and the command list) and writes user names
exactly as they are in effect, spaces included. For each key or password the
form keeps, the save copies the value in effect into `config.yaml`, including
one that comes from a `TRUENAS_*` or `SSH_*` variable or the file a `_FILE`
variable names. Admin never shows the value, and the same rules as for a hand
edit below decide which value that is.

The save can only copy what Admin gets itself. Start Admin and the main UI with
the same settings and secret files, as the published Compose files do. If only
the main UI gets a key or password, it can't use it anymore after the save.
Admin asks before it saves `default` without an API key or password, or with SSH
turned on and no SSH password or key that it can see.

**By hand.** Take a backup of `config/config.yaml`, then make the whole change
in one edit:

1. Add `systems:` with one entry, `id: default`, and put the top-level
   `truenas` and `ssh` sections under it.
2. For each `TRUENAS_*` or `SSH_*` variable that is set, write the value in
   effect into the matching field of that entry (`TRUENAS_API_KEY` is
   `truenas.api_key`, `SSH_KEY_PATH` is `ssh.key_path`; `SSH_COMMANDS_JSON`
   and `SSH_EXTRA_HOSTS_JSON` hold JSON lists):
   - A direct variable set to a blank value is ignored, so the value from
     `config.yaml` stays in effect; do not copy the blank.
   - A `_FILE` variable (for example `TRUENAS_API_KEY_FILE`) names a file,
     and that file's content, without one final line break, is the value. It
     wins over the same variable without `_FILE`. The entry has no `_FILE`
     field, so write the content itself.
   - An empty or blank file is not ignored: its content (nothing, or only
     spaces) is the value in effect, and the key in `config.yaml` is not
     used. Copy it exactly.
   - A `_FILE` variable set to a blank path is not ignored either: it names
     no readable file, so the configuration does not load until it is fixed
     or removed.
   - Copy a user name, key or password exactly, spaces included, and quote
     it as a YAML string if it could read as something else (`'true'`,
     `'null'`, `'007'`, or a value with leading or trailing spaces).
3. Restart or wait for the reload, check that `default` still connects, then
   add the new system.

Either way, the API key and passwords of `default` are then stored in
`config.yaml` in plain text and the saved entry wins: on every later load a
new value of a `TRUENAS_*` or `SSH_*` variable, or new content in its file, no
longer changes that entry. Remove those variables from `.env` once the move is
done. Until you do, the configuration still reads them on every load, so a
`_FILE` variable must still name a readable file until you remove it, or the
configuration does not load.

Keep `config.yaml` readable only by its owner and the app's own services.
Admin creates a new file with mode `0600` and keeps the mode of an existing
file (the rewritten file belongs to the account and group Admin runs as); when
a save copies a key or password from the environment into a file that group or
other accounts can read, it logs a warning and says so in the save result. A
save from Admin rewrites `config.yaml` without its comments.

## Opening view order

Each system can store a flat `view_order` containing both live enclosures and
saved storage views. Admin exposes the same setting under **Storage views →
Opening view order**.

```yaml
systems:
  - id: example-scale
    view_order:
      - view:primary-chassis
      - enclosure:enclosure-a
      - view:boot-devices
```

Use `enclosure:<id>` for a discovered enclosure and `view:<id>` for a saved or
implicit storage view. The first available entry opens when the system loads.
An explicit `enclosure_id` or `storage_view_id` in the URL still wins.

The list may be partial: missing entries are appended automatically, duplicate
or stale entries are ignored, and **Reset to automatic** stores an empty list.
Without an explicit order, the app sorts every available entry by occupied disk
count descending, keeps enclosures ahead of storage views when counts tie, and
otherwise preserves the existing order within each kind. The computed ranking
uses the already collected inventory source bundle and is recomputed after that
source refreshes.

On QuantaStor HA systems, automatic order promotes **Primary Chassis** when that
view exists, and that view follows the current pool-owner node. Without a
Primary Chassis view, the owner enclosure is promoted instead. A non-empty
administrator order takes precedence over this HA promotion.

## App tuning knobs

Useful app-level settings:

```yaml
app:
  refresh_interval_seconds: 30
  snapshot_cache_ttl_seconds: 10
  source_bundle_cache_ttl_seconds: 60
  smart_cache_ttl_seconds: 300
  sg_ses_device_cache_ttl_seconds: 300
  log_level: INFO
  debug: false
```

## What the cache TTL means

`snapshot_cache_ttl_seconds` controls how long rendered inventory snapshots
stay warm.

`source_bundle_cache_ttl_seconds` controls how long the heavier API/SSH source
payload stays warm. Leave this at least as high as the snapshot cache on
appliances with low SSH `MaxStartups` limits. If the first inventory read fails,
ordinary reads reuse that failure for the rest of the source-cache window. The
inventory API and inventory pages return HTTP 503 with the reason and a
`Retry-After` header: the seconds left before a retry can make a new attempt,
rounded up. A value of `0` means the client can retry immediately.

`smart_cache_ttl_seconds` controls selected-slot SMART detail reuse.

`sg_ses_device_cache_ttl_seconds` controls how long discovered Linux/SCALE/SES
device paths stay warm before rediscovery.

Older configs can still use `cache_ttl_seconds`; when the newer split fields
are not set, that legacy value feeds the snapshot and source-bundle caches.

Smaller:

- fresher view
- more load

Larger:

- less load
- slightly more stale view

## Command lists

Treat SSH command lists as:

- standing inventory commands

and treat things like these as:

- on-demand per-slot enrichment commands

Examples:

- `smartctl`
- `nvme smart-log`
- `nvme id-ctrl`
- `nvme id-ns`
- LED identify actions

That split helps keep the standing SSH probe lighter.

## SSH refresh load

Inventory refreshes batch configured commands and dynamic enrichment through one
SSH session per target where possible. The app also keeps each host's last
connection open for 90 seconds after a call finishes and hands it to the next
SSH call for that host, so the inventory, storage-view and SMART reads of a
refresh, and the automatic refreshes after it, reuse one login. That keeps
refreshes under sshd `MaxStartups` and under IPS "SSH scan" rules that block
five connections in two minutes. A kept connection is replaced after five
minutes, or sooner if it drops, and every replacement goes through the same
host-key check. Operators should still keep refreshes friendly to storage
appliances:

- keep `refresh_interval_seconds` at `30` or higher unless you are actively
  debugging
- prefer `source_bundle_cache_ttl_seconds` of `60` or higher for appliances with
  low SSH startup limits
- keep optional SMART and LED actions on demand instead of adding every possible
  per-disk command to the standing `ssh.commands` list
- SMART detail probes batch JSON plus text enrichment per device and serialize
  SSH sessions per saved system; after a connection startup failure, optional
  SSH batches pause briefly before retrying
- use `ssh.extra_hosts` only for real HA/peer fallback paths; stale or duplicate
  hosts can still add avoidable connection attempts
- watch app logs for SSH refresh command counts, failure counts, and duration
  after changing cache or command settings

## Persistent mapping storage

Mappings are stored in JSON on the bind-mounted data path.

That means:

- they survive container rebuilds
- they are easy to back up
- they can be exported and imported in the UI

### Mappings saved before the scoped-mapping change

Mappings saved by older releases were stored without the system and enclosure
they belong to. On a deployment with more than one configured system, or more
than one detected enclosure, such a row cannot be tied to a specific shelf, so
the app no longer resolves it: it could otherwise label or light up the wrong
physical disk on another shelf. Those bays render unmapped after the upgrade.

Nothing is deleted. The rows are still in the mapping file. To bring one back,
open the bay and save the mapping again. The save writes the current
system- and enclosure-scoped key and removes the old unscoped aliases for that
bay. Deployments with a single system and a single enclosure are unaffected,
because there is nothing to disambiguate.

## History sidecar retention knobs

If you are running the optional history sidecar, the main retention knobs are:

- `HISTORY_BACKUP_DIR`
- `HISTORY_BACKUP_RETENTION_COUNT`
- `HISTORY_LONG_TERM_BACKUP_DIR`
- `HISTORY_WEEKLY_BACKUP_RETENTION_COUNT`
- `HISTORY_MONTHLY_BACKUP_RETENTION_COUNT`
- `HISTORY_RAW_METRIC_RETENTION_DAYS`
- `HISTORY_EVENT_RETENTION_DAYS`
- `HISTORY_HOURLY_ROLLUP_RETENTION_DAYS`
- `HISTORY_DAILY_ROLLUP_RETENTION_DAYS`
- `HISTORY_BACKUP_INTERVAL_SECONDS`
- `HISTORY_RETENTION_INTERVAL_SECONDS`
- `HISTORY_RETENTION_BATCH_SIZE`
- `HISTORY_RETENTION_MAX_BATCHES_PER_RUN`
- `HISTORY_RETENTION_BACKUP_SKIP_MAX_SECONDS`
- `HISTORY_SEGMENT_CATALOG_PATH` for an already migrated segmented deployment

The default behavior is:

- take one full SQLite snapshot a day under `./history/backups`
- keep `7` of those rotating daily snapshots
- keep `4` weekly promoted copies
- keep `3` monthly promoted copies
- keep raw metric samples for `30` days and slot events for `365` days
- keep hourly metric rollups for `365` days and daily rollups for `1825` days
- run retention hourly in at most `20` transactions of `5000` rows per table

Each copy is the size of the live database, so without the backup scheduler the
default footprint is at most `14` database-sized files: `7` daily plus `4`
weekly plus `3` monthly. Lower `HISTORY_BACKUP_RETENTION_COUNT` to shrink the
short-term set; the value must be at least `1`.

When the optional backup scheduler is enabled, its daily FULL archives gradually
replace this duplicate set only when they include `history_db`, remain present
locally, are catalogued as verified and still match their catalogued size and
SHA-256 when the scheduler re-reads them. During cutover, usable local FULLs and
retained history snapshots together provide at least the existing 14-copy floor;
one first FULL therefore leaves 13 sidecar snapshots rather than collapsing the
set to one copy. The scheduler removes only the oldest excess snapshot each time
coverage grows. If scheduler retention is set below 14, the remaining sidecars
stay in place. The history service treats the newest verified FULL as its current
daily backup. Until that proof exists, history snapshots continue unchanged.
Preserved scheduler archives, newer files and unrelated files are never removed
by this replacement cleanup.

The history dashboard shows `Backup copies on disk` (bytes and number of these
copies) and, under `Database size`, how much of the file is free space that
cleanup has not handed back yet.

Set any of the four retention-day values to `0` to keep that data tier forever.
Each retention transaction commits separately, so a stop or restart resumes from
the remaining rows instead of restarting one large delete.

Retention runs on its own schedule and is not part of the backup. It prunes
whenever the snapshot taken in that pass succeeded, a snapshot on disk is
younger than `HISTORY_RAW_METRIC_RETENTION_DAYS`, or the full backup named by
`SCHEDULED_BACKUP_STATUS_FILE` (for example the backup scheduler's full class)
last succeeded within that window and included the history database. When neither is true, for
example because the backup directory is unwritable or the disk is full,
retention waits for at most `HISTORY_RETENTION_BACKUP_SKIP_MAX_SECONDS`
(`86400` by default) and the dashboard shows the reason and the time pruning
resumes. After that deadline retention prunes anyway and says that it ran
without a recent backup, so a failing backup can no longer stop pruning until
the database fills the disk. Set the value to `0` to prune immediately whatever
the backup did. This fallback applies only to unsegmented history.

**Segmented retention requires `SCHEDULED_BACKUP_STATUS_FILE` on both the
backup scheduler and History**, whether you use Compose, Kubernetes or another
runtime. Mount the same status directory writable for the scheduler and
read-only for History. Point both settings at the same file. Schedule FULL
backups that include `history_db`.

When cleanup is due and a slow collection finds no usable FULL status, the
History dashboard and `/healthz` report why cleanup is waiting. Check file
access and the age of the last successful FULL against
`HISTORY_SEGMENTED_BACKUP_MAX_AGE_SECONDS`. After two
`HISTORY_RETENTION_INTERVAL_SECONDS` intervals from the first such check, also
across restarts, `/healthz` reports `degraded` (HTTP 200). This deadline never
authorizes pruning. Cleanup still requires a recent, unconsumed FULL backup.

SQLite reuses pages released by pruning. The database file therefore plateaus
near its high-water size rather than shrinking after every pass; retention does
not run `VACUUM` or replace the live database.

History queries combine retained raw values with hourly and daily rollups.
Temperature and annualized-rate rollups use the sample-count-weighted average;
cumulative byte and power-on-hour counters use the latest value in each bucket.
Slot events remain discrete records and are unavailable before the configured
event-retention cutoff.

When `HISTORY_SEGMENT_CATALOG_PATH` is set, retention modifies only the writable
hot database. Immutable segments are never edited in place. Segment removal or
compaction requires a new complete catalog generation with matching tombstones
and `supersedes` declarations. V1-only history backup/restore and system-wide
delete, purge, or adopt operations fail closed while segmented history is
active.

If you want longer-lived copies on a different disk or NAS later, point
`HISTORY_LONG_TERM_BACKUP_DIR` at that mounted path and leave the short-term
local backup path alone.

## When to use `enclosure_profiles`

Use `enclosure_profiles` when:

- a system has front and rear SES IDs
- you want deterministic profile selection
- you want to prevent generic runtime profile fallback

## When to use a custom profile instead of code

Prefer custom YAML when:

- the geometry is new
- the slot ordering is new
- only the presentation is different

Prefer code only when:

- a whole new inventory adapter is needed
- the host needs new parser logic
- the UI model itself must change

## Reference documents in the repository

The wiki covers day-to-day setup and operation. Longer references live in the
repository under `docs/` and are linked here so they are easy to find:

- [Immutable GHCR deployment](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/IMMUTABLE_GHCR_DEPLOYMENT.md):
  pin an image digest, Compose files, and the update helper
  `scripts/update_immutable_deployment.py` to one source revision.
- [Admin trust boundary](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/ADMIN_TRUST_BOUNDARY.md):
  what the optional admin service can change and how to limit who reaches it.
- [Segmented history v2](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/SEGMENTED_HISTORY_V2.md):
  history layout, migration, query limits, backup format, and recovery.
- [Enclosure profile authoring](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/PROFILE_AUTHORING.md):
  the profile-driven layout system behind custom chassis views.
- [Read-only SSH setup](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/SSH_READ_ONLY_SETUP.md):
  the least-privilege SSH account for live slot mapping.
- [Disk replacement on TrueNAS CORE with SAS multipath](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/DISK_REPLACEMENT_CORE_MULTIPATH.md):
  operator runbook for replacing or hot-adding a disk in a dual-path shelf.
- [Inventory evidence precedence](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/INVENTORY_EVIDENCE_PRECEDENCE.md):
  how contradicting observations of the same bay are resolved by source
  strength.
- [Performance budgets](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/PERFORMANCE_BUDGETS.md):
  the deterministic 60-slot and 347-slot fixtures and the limits CI enforces.
- [Hardware report fixture intake](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/HARDWARE_REPORT_FIXTURE_INTAKE.md):
  how to contribute a sanitized hardware report that can become a parser test.
- [Private QA restore and Compose matrix](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/PRIVATE_QA_RESTORE.md):
  the release QA path that keeps public CI synthetic.
- Platform notes for
  [Quantastor](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/QUANTASTOR_NOTES.md),
  [UniFi UNVR](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/UNVR_NOTES.md),
  [ESXi](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/ESXI_PLATFORM_FEASIBILITY.md),
  [a GPU server host](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/GPU_SERVER_NOTES.md),
  and [photo-backed M.2 carrier layouts](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/M2_CARRIER_RENDERING_NOTES.md).
- [Roadmap](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/ROADMAP.md) and
  [release checklist](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_CHECKLIST.md)
  for what is next and how releases are cut. Older release notes, wraps, and
  milestone plans are kept under `docs/archive/` in the repository.
