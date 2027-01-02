# Admin UI and system setup

This page is the practical guide for launching and using the optional Admin
service.

Use it when you want:

- guided system setup
- SSH key reuse or generation
- TLS certificate inspection and trust import
- service health and, with the Docker socket, restart controls
- config/history restore bundles or frozen debug bundles
- one-click demo builder data for enclosure or storage-view testing
- reusable custom profile authoring through the dedicated builder workspace
- saved storage-view editing without changing YAML by hand

The main enclosure UI on `:8080` still works without this sidecar. The
admin page is optional and separate on purpose, but it is a normal supported
runtime service rather than a dev-only helper.

## Launch the admin UI

Use the same folder you created in [[Quick Start|Quick-Start]], where
`compose.yaml` and `.env` live.

For occasional setup, start just the named service without changing `.env`:

```bash
docker compose pull enclosure-admin
docker compose up -d enclosure-admin
```

To include admin in every startup or update, set `COMPOSE_PROFILES=admin` in
`.env`. To keep history as well, use `COMPOSE_PROFILES=history,admin`. Then run:

```bash
docker compose pull
docker compose up -d
```

Then open (use the host's IP address or `localhost`, or list a hostname in `ADMIN_ALLOWED_HOSTS` in `.env` so Admin accepts saves):

```text
http://<docker-host-ip>:8082
```

The default setup has no login. Anyone who can reach port `8082` can change
configuration and control the app's containers. The mounted Docker socket gives
the sidecar host-level container authority. Admin keeps running until you stop
it, so restrict the port, turn on Basic sign-in below or set the
[auto-stop timer](#auto-stop-timer). Auto-stop limits exposure; it is not
authentication. Cross-site browser mutations are rejected
automatically and require no first-run setting.

Read the
[Admin trust boundary](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/ADMIN_TRUST_BOUNDARY.md)
before leaving the sidecar running.

### Optional authentication

To opt into Basic authentication, add these values to `.env`:

```dotenv
ADMIN_AUTH_MODE=basic
ADMIN_AUTH_USERNAME=operator
ADMIN_AUTH_PASSWORD=replace-with-a-long-random-password
APP_PUBLIC_ORIGIN=https://storage-ui.example.test
ADMIN_PUBLIC_ORIGIN=https://storage-admin.example.test
```

In Basic mode, both origin settings are required and must match the addresses
shown in the browser. Use HTTPS through a reverse proxy or an encrypted network
path, and restrict port reachability with firewall rules or segmentation.
Segmentation limits reachability but does not authenticate a client. See
[[Advanced Configuration|Advanced-Configuration]] for the full explanation.

**System Setup** in the main UI then opens `ADMIN_PUBLIC_ORIGIN`. Set
`ADMIN_PUBLIC_URL` only if your proxy serves Admin under a path.

With the shipped Compose file, the Admin service:

- listens on port `8082`
- keeps running until you stop it, unless you set the timer below
- refuses to load inside another page, such as a dashboard tile; link to it in
  its own tab instead
- stays separate from the main UI so the read path can remain standalone if
  you do not want the extra write-capable maintenance surface up all the time

### Auto-stop timer

To make Admin stop by itself, set how many seconds it may run in `.env`, for
example one hour:

```dotenv
ADMIN_AUTO_STOP_SECONDS=3600
```

The application default is `0`, which keeps Admin running, and the Compose files
use `0` too. Compose files up to v0.24.8 use `3600`; with one of those, set `0`
to keep Admin running. Negative or malformed values are rejected. Recreate the
admin container so it receives a changed value:

```bash
docker compose up -d --force-recreate enclosure-admin
```

If the Admin service is reachable, the main UI on `:8080` also shows a
`System Setup` button that opens the same page in a new tab.

The top of the admin page now has two section targets:

- `Setup + Maintenance`
- `Enclosure / Profile Builder`

## What the page looks like


The page is organized around one saved system at a time.

The common flow is:

1. load an existing saved system into the form, or start fresh
2. inspect or pin the profile you want
3. adjust SSH, TLS, and storage-view settings
4. save the system config
5. use runtime control or backup tools when needed

## Main areas

### Existing systems

Click a saved system's button to load it into the editor, and check the
**System ID** shown in the editor before saving. Choosing an entry in
**Selected system** only updates the summary and **Delete** target.

Use **New system** when you want to create a new system entry instead of
editing an existing one.

Changing the **System ID** saves a copy, not a rename. Saved API keys and
passwords stay with the old ID, so enter them again for the copy. Admin marks
the boxes and asks before it saves a copy without them. The copy keeps the
other settings and the storage views with their saved values, but not the old
system's shelves and unassigned drives. Check that the copy works before you
delete the old system.

Use **Delete** when you want to remove the saved config entry. Pair it
with the **Also delete its history** checkbox when you really want a clean break
instead of keeping the old sidecar rows around for later adoption or orphan
cleanup.

### BMC-only systems

Choose **New system**, not a copy. Select the chassis layout. If Admin asks
for **First BMC bay number**, use **Check BMC bay numbers**. It can suggest
0 or 1 if only one fits. It does not fill in the field or save anything.
If both fit, check the controller's numbering rather than guessing. Confirm
the first number, save and check a known bay with its Locate light.

You cannot switch an existing entry to fixed numbering in place. Use a new
ID so the drawing does not put a different disk beside an old note. See
[[Troubleshooting|Troubleshooting#bmc-bays-are-unknown]].

### Profile catalog and preview

The right side of the page shows:

- the currently pinned or inferred profile preview
- the loaded profile catalog

This is where you confirm the intended chassis shape before you save.

### Enclosure / profile builder

The Admin service now also has a dedicated builder workspace for reusable
custom chassis profiles.


Use it when you want to:

- clone a built-in profile into a custom `profiles.yaml` entry
- tweak the profile label, face style, latch edge, row groups, or bay count
- generate common row-major or column-major slot-ordering patterns
- save an explicit custom `slot_layout` without hand-editing YAML

The current builder intentionally stays preset-driven. It can save rectangular
grids, common slot-ordering presets, and explicit `Custom Matrix` layouts, but
it does not yet try to be a full drag-and-drop freeform editor.

### Storage views

The Admin service now uses one grouped `Add Storage View` flow.

That means:

- live discovered enclosures still auto-populate later in the main UI
- saved chassis layouts come from the profile catalog
- virtual/internal layouts still come from templates like:
  - `4x NVMe Carrier Card`
  - `2x M.2 carrier (passive)`, for a plain two-slot card where each drive is
    its own NVMe device
  - `SATADOM Pair`
  - other manual/internal group templates

If a live enclosure already auto-populates for the loaded system, the add list
hides the duplicate saved chassis option so the admin UI does not encourage
live-versus-saved clones. The Supermicro AOC-SLG4-2H8M2 card and the FatTwin
rear 2-bay group are listed once, as internal views.

The system's **Chassis layout** list offers chassis and shelf layouts only. An
M.2 card or a rear 2-bay group is added here as a storage view instead. A
system already saved with one of those layouts keeps it, shown as
`Current: <layout>`, until you pick another.

A system with no saved views shows a generated **Primary Chassis** that uses
the system's **Chassis layout**. Saving without changing the storage views
leaves it unsaved, so a later layout change still reaches it. Editing, adding,
reordering or deleting a view saves the remaining views, still without a pinned
layout unless you pick one. Deleting every view stores
`auto_storage_views: false`, and Primary Chassis is not generated again. The
main page labels a chassis view without its own layout **Chassis** and one
with a pinned layout **Saved view**.

### SSH key and runtime commands

Use the SSH section when you want to:

- point at an existing key under `config/ssh`
- generate a fresh Ed25519 keypair
- inspect the recommended runtime command list for the target host

Admin never fills the SSH host or the one-time account setup host from the BMC
address. When SSH is enabled and the SSH host is blank, saving is refused on
`ipmi` systems and when the main address matches the BMC address (ignoring case,
scheme, port, path, and trailing dot), unless a QuantaStor HA system has node
entries with SSH hosts. Turning SSH off saves a blank SSH host. A typed SSH or
account setup address always takes precedence. The account setup host follows
the SSH host until edited. When the SSH host matches the BMC address in the
form, Admin displays `This is also the BMC's address.` beside the field.

For an existing system, check **SSH Key Source**. Admin preselects the key
marked **Provided by the platform** when the shared config names it with
`ssh.key_id: reader` or gives its matching path. Enter the separate one-time
login and run **Check setup**. Compare the service key name and SHA256
fingerprint with your secret store before choosing **Set up the user**.
Both actions read the public key in Admin, not the UI's private file.

If you see **No key selected**, choose the system's key under **Use an
existing key**. Setup stays disabled until you choose a key. If the named key
is unavailable, check its public mount and refresh. Admin never substitutes
another key. For Git-managed config, set `ssh.key_id` on that system in Git.
**Type a path** is an advanced override for other keys.

Only the UI can log in with a platform key. For QuantaStor HA node discovery
or ESXi host preparation from Admin, choose **Password only (no key)** and
provide a password. Switch back to the platform key before saving.

#### Kubernetes and secret stores

Set both environment variables on the **Admin container**. For example:

```yaml
env:
  - name: KEY_LIBRARY_EXTERNAL_DIR
    value: /run/reader-public
  - name: KEY_LIBRARY_EXTERNAL_RUNTIME_DIR
    value: /run/reader-private
```

Set `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` on the UI too, pointing to its own
private key directory. The UI does not need Admin's public mount.
Have an init container copy only public keys to regular files in a dedicated
volume mounted read-only at `/run/reader-public` in Admin. Mount the matching
private keys as regular files only in the UI at `/run/reader-private`.
The UI rejects symlinks, including projected Secret links. The second variable
tells Admin which picker paths correspond to platform names, not where to
open a key. Saving a new platform selection records `ssh.key_id`.
For example, `reader.pub` or `reader` in Admin maps to `/run/reader-private/reader`
in the UI. Keep both directories separate from each other and from the managed
key mounts. Use one OpenSSH public line per file (16 KiB maximum). If both
files exist, both must contain the same public key. Admin skips malformed or
unreadable entries and symlinks, including projected Secret symlinks. Use regular
files, not a direct symlinked projection. Rotate or remove these keys through
the platform, then refresh the list and check the fingerprint again.

Compose keeps the `config/ssh` and `/run/ssh` mounts. With both variables
unset, only managed keys appear. Listing no longer creates `config/ssh`;
generating a key creates it if needed.

#### Saved commands

Saved SSH commands are hidden when an existing system is loaded. The editor
shows placeholders rather than returning the command text to the browser. The
server resolves the saved list only when generating the bootstrap permission
preview or applying the one-time setup action.

This is especially useful on CORE and SCALE systems where the main UI can use
richer SSH detail, LED control, and CORE SAS fabric/topology diagnostics.

For TrueNAS CORE and SCALE, the permission preview is the same one-line
`midclt call user.update USER_ID '{...}'` payload the bootstrap action applies
after resolving the service account's middleware user id. For Linux and QuantaStor,
the preview remains the generated sudoers content.

SCALE/Linux SAS transport enrichment needs no bootstrap or sudo rule. The app
automatically runs one fixed, bounded `/usr/bin/python3 -I -c` survey of sysfs
as the read-only SSH account. Do not grant Python sudo access or add it to the
standing runtime command list. A command gateway must allow only the exact
fixed survey in `app/services/linux_sas_transport_read.py`. Missing Python,
unreadable sysfs or a survey limit leaves the existing SES-only map available.

For VMware ESXi, the Admin service now keeps the setup intentionally narrower:

- the recommended saved SSH user stays `root`
- **Password only (no key)** is a first-class option when the host is using
  direct root password auth instead of a mounted key
- **Check SSH connection** shows the host key. Compare its fingerprint with the
  one on the host's own console, then choose **Trust this host key**. Admin sends
  the password only after that, and says whether the login works. The button is
  there for every platform that uses SSH
- the path stays read-only and SSH-only
- the Linux one-time bootstrap and sudoers preview flow stay disabled because
  ESXi is not using Linux sudo

### Check one-time account setup

On Linux and QuantaStor, **Check setup** summarizes `sudo -l -U` for the
service account. Admin refuses `ALL`, directory and wildcard command grants
and membership in `sudo`, `wheel` or `admin`. A command with the separate word
`ALL` as an argument is refused too, because the listing does not reliably show
where one command ends and the next begins.
Global `Defaults requiretty` can block this check even as root
because setup uses SSH without a terminal. If the listing fails, setup stops.

Check the listed files and unsafe arguments. Setup reports deny rules separately
and shows a fresh command summary after installation. If the listing includes
`SETENV:`, Admin leaves other fragments in place: removing a later rule could
restore the earlier permission to set environment variables.
**Remove other sudo grants for this user** is off by default. It archives only
dedicated fragments with single-command `ALL=(root) NOPASSWD:` lines and an
optional `!requiretty` default. Admin reports the backup directory, validates
with `visudo -c` and restores on failure. Review other files separately.

On TrueNAS, Admin replaces recognized legacy passwordless commands. Check any
other commands under **Credentials > Users > Edit > Allowed sudo commands with
no password** on SCALE or **Accounts > Users > Edit > Sudo Commands** on CORE.
Do not use an administrator or shared account.

On TrueNAS, setup reads the user's SSH public keys with `user.query` and
merges the selected key through `user.update`, even when sudo setup is off.
It keeps other keys and existing options, and collapses repeated copies of
the selected key with the same options. Linux and QuantaStor append only a
missing key. A different comment does not make a key new.

Use **Check setup** before **Set up the user**. Admin checks the host key and
asks which login methods the server accepts before offering credentials. If
the method is available, it logs in to check the platform, account and sudo
policy without installing anything. Setup repeats the checks on the same SSH
connection it uses for installation. Correct hard failures and check again.
You can retry after a connection error. Account setup always requires a
verified key, even if runtime strict checking is off. Enter each SSH target
in the bootstrap **Host** field separately, including extra hosts and HA nodes. Confirm
the SSH port. For an unknown host, compare the presented SHA256 fingerprint
with a trusted channel before choosing **Trust this host key**. A changed key
blocks setup. Verify the rotation independently before choosing **Replace the
saved host key**. The action checks the key again without logging in and
updates only this endpoint in the selected system's trust file. A system that
isn't saved yet uses the shared trust file, even if a saved system with the same
host name has its own. For hashed
entries, the hostname must match the configured spelling or its lowercase
form, including the brackets and port for a nondefault port. Setup can read
linked trust files, but Trust and Replace refuse symlinks, shared hard links
and files larger than 4 MiB. They also refuse updates that would remove group
read access. Run **Check setup** again.
Restore any temporary SSH settings after setup.

| Code | What to do |
| --- | --- |
| `host_key_rejected` | Verify the fingerprint independently. Use Check setup to trust a new key or confirm a replacement. |
| `auth_password_disabled_scale` | Use key login, or in Credentials > Users edit the setup user (including root). Turn on **SSH Access**. If **Disable Password** is checked, clear it and set a password. Then select **Allow SSH Login with Password (not recommended)**. TrueNAS refuses that option for a user other than root without a valid home directory and login shell. In System > Services > SSH enable **Allow Password Authentication**. |
| `auth_password_disabled_core` | In Services > SSH > Configure enable **Allow Password Authentication** and, for root, **Log in as Root with Password**. |
| `auth_password_disabled_linux` | On Linux or QuantaStor check `PasswordAuthentication`, `PermitRootLogin` for root and `Match` blocks in `/etc/ssh/sshd_config`. Reload sshd after changes. |
| `auth_publickey_disabled` | Check `PubkeyAuthentication` or use another setup account. |
| `auth_failed_credentials` | Verify the username and password or key. For root, also check the platform settings above even if SSH offered password login. |
| `platform_mismatch` | Verify the target and switch Platform to the detected system. |
| `freebsd_unsupported` | Plain FreeBSD is not supported by Linux setup. For TrueNAS CORE, check the `midclt` installation. |
| `scale_midclt_missing`, `core_midclt_missing` | Check Platform and the setup user's PATH for `midclt`. |
| `scale_account_required` | Create or correct the local service account in Credentials > Users with a home under `/mnt` or `/home`. |
| `scale_root_uid` | The account has UID 0, so it is a root account. Use a dedicated service account. |
| `core_account_required` | Use a dedicated local account in Accounts > Users, not a built-in or directory account. |
| `scale_account_unverified`, `core_account_unverified` | Admin could not read the service account from TrueNAS. Check the account in Credentials > Users on SCALE or Accounts > Users on CORE and the setup user's middleware access, then retry. |
| `scale_admin_group` | The account belongs to `builtin_administrators`. Use a dedicated local service account without full admin access. |
| `scale_full_admin` | The account has the `FULL_ADMIN` role, usually through `builtin_administrators` or another group. Use a dedicated local service account without full admin access. |
| `scale_group_sudo` | One of the account's local groups grants sudo commands. Use a dedicated local service account without group sudo grants. |
| `scale_admin_group_missing` | TrueNAS SCALE middleware did not return `builtin_administrators`, so Admin could not verify admin membership. Nothing was changed on the host. |
| `scale_roles_unverified` | Admin could not read the `roles` field returned by TrueNAS SCALE `user.query`. Nothing was changed on the host. |
| `scale_groups_unverified` | Admin could not verify `builtin_administrators` or the service user's local group sudo grants from TrueNAS SCALE middleware. Nothing was changed on the host. |
| `core_account_missing`, `core_home_invalid`, `core_home_outside_mnt` | Provide a Home directory under `/mnt` on a pool for creation or correct the account in Accounts > Users. |
| `sudo_password_required` | Use root or a setup user with passwordless sudo for `sudo -n true` and `sudo -n /bin/sh -s`. |
| `sudo_visudo_required`, `sudo_includedir_missing`, `sudo_includedir_unwritable` | On Linux or QuantaStor check `visudo`, the active includedir in `/etc/sudoers` and root write access to that directory. CORE and SCALE use middleware instead. |
| `linux_admin` | On Linux or QuantaStor, the account has admin rights, or a new account would get them from a group or an existing sudo rule. Change that rule or group, or use a limited account. |
| `user_management_unavailable` | The account doesn't exist and the host has no `useradd`. Install it or create the account yourself. |
| `sudo_no_devices` | Sudo is older than 1.9.10 and the host shows no supported disks or shelves. Check device access. |
| `key_merge_failed` | TrueNAS did not return the account's SSH keys in a readable form. Check the account in TrueNAS. |
| `preflight_failed` | Check the setup user's shell and permissions. Admin could not confirm the checks. |

### If setup stops halfway

**Check setup** finds most problems before anything is changed. A few show up
only once the account exists, such as a sudo rule that names it through an
alias. The SSH key is installed last.

On Linux and QuantaStor, setup then removes what this run created: the account,
its home folder, the key, new folders and the sudo rules. It never removes an
account, home folder, key file or sudo file that was there before. If setup
can't be sure that something is its own, it leaves it. The message lists what is
left and how to remove it. If the connection drops, the message says where to
look on the host.

On TrueNAS nothing is undone. The message names the account that was created or
the key and sudo commands that were already saved.

### ESXi host prep / vendor tool upload

The setup form now also includes an ESXi-only `Host Prep / Vendor Tool Upload`
panel for operator-supplied vendor packages.


Use it when the host needs something like Broadcom StorCLI before the main UI
can enrich controller-backed disks properly.

The current workflow is intentionally conservative:

- choose a `.zip` offline bundle or `.vib` from your machine
- keep the incoming upload spool under `/app/host-prep`, then stage the package
  there on the dedicated disk-backed `host-prep-staging` Compose volume; no
  other shipped service mounts this volume. Complete packages have their own
  folder there, `esxi-packages`, so a backup or an unfinished upload beside it
  doesn't count as a package
- save the system first; before that, Admin installs nothing on the host
- use the SSH host, user, and password-or-key settings from the form
- upload it to the host and run the matching `esxcli software component apply`
  or `esxcli software vib install` command
- get back a short verification summary instead of only a blind success/fail

Each command on the host has the SSH timeout from the form, at least 120 seconds,
and the copy to the host has 15 minutes. If the install command gives no result in
that time, Admin says that the outcome is unknown: the host can still be working
on it. Check `esxcli software component list` (`.zip`) or `esxcli software vib list`
(`.vib`) on the host before you install the package again.

Important guardrails:

- the project does **not** bundle Broadcom or other vendor binaries
- the temp area is just staging space, not long-term package management
- on startup, the admin service prunes service-owned staging artifacts stale for 24 hours
  by default; change `ADMIN_HOST_PREP_STALE_TTL_SECONDS` to choose a different
  retention window, or set it to `0` to disable automatic pruning
- aggregate admission defaults to at most 8 retained packages and 2 GiB across
  restarts; tune `ADMIN_HOST_PREP_MAX_PACKAGES` and `ADMIN_HOST_PREP_MAX_BYTES`
  for the Docker host, and remove unsafe/unaccountable entries manually rather
  than expecting the service to delete them to make room. If something in
  `esxi-packages` isn't a complete package, an upload is refused and the message
  names the folder
- this path is for one-time host prep / remediation, not ongoing RAID control
- if a host only needs BMC-backed inventory, you can still use the `ipmi`
  platform and skip ESXi SSH entirely

### TLS trust

Use the TLS inspection area when the remote host is using a private CA or
self-signed certificate and you want verified HTTPS instead of setting
`verify_ssl: false`.

Choose **Show certificate** to inspect the presented certificate and compare
its SHA-256 fingerprint on the storage box itself.

- For an unpinned system, choose **Pin this certificate** to save and verify
  only that leaf certificate, then save the system. Certificates from a public
  CA (or a private CA bundle you imported) do not need pinning so renewals keep
  working.
- For a pinned system, choose **Show certificate** first, then pick
  **Replace saved certificate** to replace the pin or **Add for other
  controller** for an HA pair (up to four certificates in the pin file,
  128 KiB total). Nobody needs to edit a PEM file by hand. On QuantaStor,
  save the system first before running HA node discovery.
- Importing a CA bundle, changing platform, switching to HTTP, or turning off
  certificate checks clears pinning when you save. Admin warns before a save
  turns pinning off.
- If the system now has a certificate from a public CA, empty **Extra certificate
  file (PEM)**, enter the API key or password again and save. Certificate checks
  stay on.
- Pinning needs an address that starts with `https://`.

### Runtime control

Open **Containers** to check Main UI, History and Admin. With a working Docker
socket, the cards show container state, restart needs, running versions and the
latest stable release. You can start, stop or restart the main UI and History
and pause them for maintenance.

If Docker cannot answer or none of the configured names match, Admin explains
why controls are unavailable and checks the services directly. If only some
names match, Docker controls remain available for those containers and missing
ones show **Unknown**.

Without the socket, Admin also checks each service directly. **Up** means `/livez`
answered HTTP 200 with `status: ok`. **Down** means the check returned a server
error (HTTP 5xx). **Unknown** means Admin could not verify health, for example
a timeout, a redirect or an invalid reply. It does not mean the container
stopped. Cards show the reported version and response time when available.
There are no service controls in this mode. Backup and debug exports run
without pausing services. Debug snapshots report the container state as
**Unknown** because a health check cannot confirm that a writer stopped. They
keep the reason and the health check result in separate fields.

The optional backup scheduler has its own read-only card in this mode.
Admin checks `/internal/healthz` on the shared `BACKUP_SCHEDULER_SOCKET`
within the same deadline. A missing or unreachable socket shows **Not running or
not reachable**.
A successful check means the scheduler answers, not that backups are current.

On Kubernetes (including k3s), a nonblank `KUBERNETES_SERVICE_HOST` selects
same-pod checks even with a mounted socket. Set `ADMIN_RUNTIME=kubernetes` to
force this mode or `ADMIN_RUNTIME=docker` to use a mounted Docker socket instead.
Restart or update services through your deployment (GitOps or kubectl).
Leave `ADMIN_AUTO_STOP_SECONDS` at `0` on Kubernetes. Otherwise the timer stops Admin
and Kubernetes normally starts it again, repeating the cycle.

No Kubernetes API access or service account token is needed. Admin displays
`POD_NAME`, `POD_NAMESPACE` and
`NODE_NAME` only if supplied, for example via the downward API fields
`metadata.name`, `metadata.namespace` and `spec.nodeName`. It cannot see
container restart counts.

Override these URLs in Admin's environment if the services run elsewhere.
Compose uses its internal service names, not the host's published ports.
Outside Compose and Kubernetes the same Compose defaults apply, so set the
URLs below explicitly. Also set `HISTORY_SOURCE_BASE_URL` for History to the
UI base URL it can reach, without `/livez`.
On Kubernetes, missing, blank or unchanged Compose defaults copied from an
older `.env.example` select loopback. Admin checks port `8002`, not the host
port published by `ADMIN_PORT`. If Admin listens on a different port, set
`ADMIN_CONTAINER_ADMIN_LIVEZ_URL`. For separate pods, use the fully qualified
Service name, for example `http://enclosure-ui.storage.svc.example.test:8000/livez`.
Replace `storage` and `example.test` with your namespace and cluster domain.

| Variable | Kubernetes | Compose without a socket |
| --- | --- | --- |
| `ADMIN_CONTAINER_UI_LIVEZ_URL` | `http://127.0.0.1:8000/livez` | `http://enclosure-ui:8000/livez` |
| `ADMIN_CONTAINER_HISTORY_LIVEZ_URL` | `http://127.0.0.1:8001/livez` | `http://enclosure-history:8001/livez` |
| `ADMIN_CONTAINER_ADMIN_LIVEZ_URL` | `http://127.0.0.1:8002/livez` | `http://127.0.0.1:8002/livez` |

Use direct HTTP or HTTPS URLs without credentials. Only the read-only health
checks described here use these limits, not the version lookup when Docker
controls work. The `/livez` checks send a GET, never follow redirects and accept
at most 16 KiB. They run together on refresh.
`ADMIN_CONTAINER_VERSION_PROBE_TIMEOUT_SECONDS` defaults to 1.5
seconds, limited to 0.1 through 5 seconds for these checks.

### Runtime behavior

Open **Timing and Admin addresses** to change the cache and refresh times.
**Admin service address** is the address the main UI checks. **Admin browser
address** is where **System Setup** opens. Use HTTP or HTTPS with a host and
no username or password, or clear the field to stop using a saved address.
If a saved address cannot be used, the app starts without it, shows a blank
field and names the setting. Enter a valid address or tick **Remove the
saved** address, then choose **Save settings**.

`ADMIN_SERVICE_URL` and `ADMIN_PUBLIC_URL` take precedence over saved values.
The v0.24.11 Compose file sets `ADMIN_SERVICE_URL` for both services. If you
kept an older file, check the main UI's environment before relying on the
service address shown in Admin.

Fields owned by `.env` stay read-only and show their source. Fields owned by
admin runtime overrides are editable and save to
`config/runtime-overrides.yaml`. The main UI applies saved values when it next
handles a non-static page or API request; no restart is needed. Only settings
that need a new process (see [[Advanced Configuration|Advanced-Configuration]])
show a **Restart main UI now** button next to the save result.

## Backup, restore, debug, and demo data

Keep a copy of the backup passphrase off this server. It unlocks private keys
in encrypted Full backups, including offsite copies. Save `.env` separately.

Admin has Docker control only when it can read the containers. With Docker
control, Admin stops the main UI and History in any non-stopped state and
verifies from Docker that they stopped before replacing data; a missing
container does not block a restore. Whenever Admin cannot read the containers
(Kubernetes, no Docker socket, denied or unresponsive socket, a folder at that
path, or none of the configured containers found), both uploaded and library
restores stay available after one extra confirmation naming the risk, and the
server requires that confirmation too. No cluster permissions are needed by
Admin. Issue #2054 will let Admin pause its own parts before a restore. See
[[Backup, Restore, and Debug Bundles|Backup-Restore-and-Debug-Bundles#pause-writers-before-restoring]].

The setup page exposes these tools, but the detailed guidance now lives on
separate pages so the setup walkthrough stays readable:

- [[Backup, Restore, and Debug Bundles|Backup-Restore-and-Debug-Bundles]]
  explains full backups, encrypted secret-material exports, debug bundles, and
  safe restore patterns.
- [[Demo and Offline Workflows|Demo-and-Offline-Workflows]] explains how the
  local `Add a sample system (fake data)` seed differs from offline snapshots, debug
  bundles, full backups, and the public demo site.

The short rule: use the Admin service for real local maintenance, but keep
demo/offline artifacts visibly separate from restore-grade backup bundles.

## History maintenance and recovery

The same backup/restore area now also holds the safe cleanup tools for saved
history:


Use that panel when you need to:

- purge orphaned history after deleting or renaming a saved system
- adopt removed-system history into a new saved `system_id`
- export a bundle before destructive cleanup

The detailed operator guidance lives on:

- [[History Maintenance and Recovery|History-Maintenance-and-Recovery]]

## Good first-time pattern

For a first-time setup on a new host:

1. start the main UI and confirm basic inventory loads
2. start the Admin service on `:8082`
3. load or create the target system entry
4. configure SSH if you want richer mapping, SMART, or LED support
5. inspect TLS trust if the host uses private certs
6. add only the storage views you actually need
7. save
8. for ESXi, use `Host Prep / Vendor Tool Upload` only if the validated read
   path still needs a vendor package such as StorCLI
9. go back to the main UI and verify the new live or saved runtime targets

If you also need a custom chassis profile, do that in the builder workspace
after the basic system entry is saved, then come back to the setup view and
attach the new profile-backed saved chassis layout there.

## Related pages

- [[Quick Start|Quick-Start]]
- [[SSH Setup and Sudo|SSH-Setup-and-Sudo]]
- [[Live Enclosures and Storage Views|Live-Enclosures-and-Storage-Views]]
- [[History and Snapshot Export|History-and-Snapshot-Export]]
- [[Backup, Restore, and Debug Bundles|Backup-Restore-and-Debug-Bundles]]
- [[Demo and Offline Workflows|Demo-and-Offline-Workflows]]
- [[Public Demo Site|Public-Demo-Site]]
- [[Advanced Configuration|Advanced-Configuration]]
