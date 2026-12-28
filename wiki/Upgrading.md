# Upgrading

Use this page when a new release is out. The main UI header shows
`Update available` with the new version when one exists.

## Before you start

For [v0.24.11](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_NOTES_0.24.11.md):

- **Before updating**, make and verify an encrypted FULL backup in Admin.
  Select History, SSH keys, TLS trust and known hosts. Keep the passphrase
  off the server. Save `.env`, your Compose files and your image digest too.
- **Bay colours:** a green bay may turn blue and say **Unknown** or **Health
  not reported**. This is not a new fault. Green now requires a good health
  report. A failed SMART health check turns the bay red. A timeout leaves
  the last reading with its original time.
- **BMC-only systems:** if you see **Bays can shift**, match the serial
  number on the disk to the one on the page before pulling it. If you cannot
  confirm the match, stop. For fixed bays choose **New system** in Admin.
  Use an ID you have never used, select the layout and confirm the first BMC
  bay number. Check a known bay with its Locate light. Notes, assignments,
  saved views and bay History stay with the old ID.
- **Scheduled Full backups:** existing schedules still leave out SSH keys,
  TLS trust and known hosts until you switch them on under **Backups**,
  **Edit settings** and restart the scheduler. New schedules in Admin
  include them by default if there is no backup section yet. Offsite copies
  can hold private keys too. Manual encrypted backups now select all three
  from the start and stop if one can't be read; clear that group to go on.
- **Backup folders:** if two destinations spell the same folder differently,
  the scheduler refuses the second until you change its folder or disable it.
  First save a separate copy of anything marked **Keep** only there.
- **Admin addresses:** the app ignores an unusable address and names the
  setting to correct. Check **Timing and Admin addresses**. If you adopt
  the new Compose file, it sets `ADMIN_SERVICE_URL` for Admin as well as
  the main UI. Changing only the image does not change your Compose file.
- **Going back to v0.24.10:** use the old image and restore the encrypted
  FULL backup you made before updating. You lose later changes. v0.24.10
  refuses backups from v0.24.11. If you keep the newer files instead, make
  both changes before starting v0.24.10:
  1. Remove `backups.full.include_keys` from `config.yaml`. Even `false`
     prevents the old scheduler from starting.
  2. Do not keep a BMC-only entry with a confirmed first bay number. Return
     to the old entry. v0.24.10 warns and ignores `first_bmc_bay_number`.
     Where the layout gives no number, it uses the sorted list of reported
     bays. A gap can shift disks on the drawing.

For [v0.24.10](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_NOTES_0.24.10.md):

- **If you shared files from v0.24.9 or earlier:** redacted snapshot exports
  (**Redact sensitive IDs**) made by v0.24.9 and earlier can still contain real
  serial numbers and disk IDs, and debug bundles made with **Remove passwords
  and keys** can contain passwords that were typed into saved SSH commands.
  Files saved earlier do not change: treat them as containing those values,
  change any such password, and make a new copy after updating.
- **Embedding pages:** Admin can no longer be shown inside another page, such
  as a dashboard tile; link to it in its own tab instead. The main page can
  still be embedded, and risky actions inside a frame use the browser's own
  confirmation question again as in v0.24.9 (open the app in its own tab if
  your browser blocks frame prompts).
- **Request and import limits:** requests and bay-assignment imports far above
  any real size are now refused, and the error names the limit.
- **Linux and QuantaStor account setup:** setup now installs the SSH key as the
  service account. If the service account's home folder is missing or owned by
  root below a group-writable folder (for example `/usr/local` on Debian),
  setup refuses instead of changing it; create the home folder for the account
  first or move it under a root-owned folder such as `/home`. Existing accounts
  keep working.
- **Missed nightly full backups:** if the backup scheduler's nightly full
  backup misses two scheduled runs (plus a short schedule margin), health on
  the main page, Admin and the Backups page turns yellow and says **Full backup
  is late**. One missed night stays quiet.
- **Going back to v0.24.9:** start the v0.24.9 image and restore the encrypted
  FULL backup from before the update (v0.24.9 refuses backups created by
  v0.24.10). Finish any interrupted segmented History restore before going
  back, because v0.24.9's segmented recovery command does not clear a
  `*.damaged-before-restore-*.pending` lock on its own.

For [v0.24.9](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_NOTES_0.24.9.md):

- **Debug bundles:** v0.24.9 fixes **Remove disk serial numbers** so it replaces
  serial numbers, WWN, LUN and GPT IDs, SAS addresses and multipath names across
  every file in the bundle, including replaced-disk history, saved views, notes
  and labels. Bundles already created with v0.24.7 or v0.24.8 can still hold
  real identifiers even if scrubbing was turned on; treat any shared ones from
  those versions accordingly, and still inspect every new bundle before sharing.
- **Admin keeps running by default:** new Compose files and `.env.example` set
  `ADMIN_AUTO_STOP_SECONDS=0`. An existing `.env` value (such as `3600` copied
  from an older `.env.example`) still applies; an older Compose file without an
  `.env` setting still stops Admin after an hour. Admin has no login by default,
  so restrict port `8082`, turn on Basic sign-in or set the timer. See
  [Admin UI](#admin-ui).
- **Read-only display and managed Admin:** `UI_READ_ONLY=true` and
  `ADMIN_CONFIG_SOURCE=managed` are new and off by default. Older Compose files
  do not pass them through. See
  [[Advanced Configuration|Advanced-Configuration#read-only-displays-and-managed-settings]].
- **Failed disks:** SMART health texts such as `FAILED!` and SAS failure
  predictions now count as failed disks (including on QuantaStor and Proxmox),
  and History remembers failed disks across restarts and unread bays until they
  read healthy, leave the bay or their system is removed. Unclear texts such as
  `STANDBY` show as `no clear result` and no longer clear a failure. Check the
  new **Failed disks** line on the History page after updating.
- **Lost History and interrupted restores:** if the History folder is suddenly
  empty, backups of the earlier History now stay protected and the app warns
  **"The earlier History is gone"** until you mount the folder, restore or
  choose **Start over**. If a restore is interrupted, Admin, the main page and
  History warn you and History waits instead of starting empty. Older Compose
  files lack the `./backup-status` mount on Admin; copy it from the current
  `docker-compose.yml` so Admin can see backup status.
- **QuantaStor:** check the API chip after updating. Failed or damaged API
  requests now show `partial` and mark affected bays `Unknown` instead of
  `Empty`; History waits when a request leaves bays incomplete.
- **Saved views and Storage Fabric:** disabled or hidden saved views no longer
  take disks from shown views (a wrongly empty view will get its disks after the
  update). Storage Fabric's healthy status chip now reads `STORAGE DATA LOADED`
  instead of `STORAGE OK` and turns red for critical Topology checks.
- **`.env` and Compose:** `APP_CACHE_TTL` and `APP_REFRESH_INTERVAL` are now
  commented out in `.env.example`; delete them from your `.env` if you copied
  the whole file earlier, to restore the 60-second appliance-answer cache and
  Admin's Timing fields. Set `RELEASE_CHECK_ENABLED=false` in `.env` (not only
  `config.yaml`) to stop update checks in History too. Take the updated Compose
  file if you moved files with `PATH_*` or `APP_CONFIG_PATH` so backup jobs
  include them.
- **Backups and monitoring:** an unmounted `filesystem` backup target disk now
  stops copies and degrades `/healthz` instead of writing to the app's own disk.
  Missing or unreadable configured backup status files now report `degraded`
  (`Backup status unavailable`, HTTP 200) on UI `/healthz` and expose
  `truenas_jbod_ui_backup_status_available`.
- **Admin API scripts:** restoring when Docker lists neither the main UI nor
  History under the expected container names now requires `confirm_unpaused=true`.
- **Going back to v0.24.8:** start the v0.24.8 image and restore the encrypted
  FULL backup from before the update (v0.24.8 refuses backups created by
  v0.24.9). Remove `esxi-packages` inside `ADMIN_HOST_PREP_TEMP_DIR` or v0.24.8
  Admin refuses new ESXi package uploads. Finish any interrupted restore first,
  or remove both `.truenas-jbod-ui-restore-interrupted` marker files if you
  finish it under v0.24.8.

For [v0.24.8](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_NOTES_0.24.8.md):

- **Debug bundles:** don't share them from v0.24.7 or v0.24.8. A bundle can
  still contain real serial numbers, disk IDs and device names, even if **Remove
  disk serial numbers** is on. Bundles you have already shared from those
  versions can contain them, too. Fixed in v0.24.9.
- **Bay numbers:** on TrueNAS CORE, SCALE without SES data, QuantaStor, ESXi and
  BMC-only systems, the Dell MD1280 and UniFi layouts now print the numbers on
  the chassis, one more than before (01 to 84 instead of 00 to 83). No disk
  moved, and assignments, notes, lights and History stay on their bay. A layout
  with its own first bay number now prints that, too. To keep the old numbers on
  a relabelled shelf, see
  [[Profiles and Custom Layouts|Profiles-and-Custom-Layouts]].
- **Locate light:** with a Supermicro BMC on CORE, SCALE or QuantaStor, the light
  now follows the bay and no longer the disk assigned to it. If you used
  assignments to correct wrong bay numbers, it can come on at another bay than
  before. Compare the serial number before you pull a disk.
- **Saved views:** a saved serial number now also matches if only upper and lower
  case differ. Such a view can show its drives in another order than before,
  although no disk moved. Check the serial number before you pull a drive.
- **TrueNAS SCALE:** **Check setup** and **Set up the user** refuse an account
  with `FULL_ADMIN` rights or sudo commands from one of its groups. Use a separate
  local account. An account that is already set up keeps working.
- **Certificates:** pinning is new and stays off until you turn it on. See
  [Admin UI](#admin-ui).
- **Backups:** an old backup is deleted only when enough newer ones in the same
  place contain everything in it, so more can stay than your limit says. Check
  the free space, and check on the **Backups** page that the newest full backup
  contains History. The one-shot job never deletes `.7z` archives from before the
  update. A missing or damaged History database now makes a backup fail. In
  v0.24.8 the scheduler still counts a new, empty one as History, so keep a full
  backup in a place that the app doesn't clean up.
- **Monitoring:** `/healthz` reports `degraded` (HTTP 200) when an automatic
  refresh fails.
- **Going back:** start the old image and restore the backup from before the
  update. Finish an interrupted restore first (a `.pending` file next to the
  History database): v0.24.7 would start with an empty History.
- If a proxy filters Admin routes, allow `POST /api/admin/system-setup/preflight`
  for **Check setup**. Select a service key for both the check and setup.
  On SCALE, a non-root setup user needs a valid home directory and login
  shell before you can allow SSH password login.
- **Admin API clients:** When saved systems share an SSH hostname but use
  separate `ssh.known_hosts_path` files, send the selected system's `system_id`
  in the JSON body of `POST /api/admin/system-setup/preflight`,
  `POST /api/admin/system-setup/bootstrap` and `POST /api/admin/ssh-keys/trust-host`
  (Trust and Replace). An ambiguous request without an ID or a request with a
  stale ID returns HTTP 409. Save a new system first if its hostname is ambiguous.

For [v0.24.7](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_NOTES_0.24.7.md):

- Remove `ADMIN_CLEAN_BACKUP_TARGETS_JSON=[]` before updating. Admin now
  refuses to start with an empty list. Unset it for `["ui","history"]` or
  specify a nonempty subset.
- Keep a verified encrypted FULL backup and separately preserve any custom
  host pins missing from the old backup. For a restore with custom **Known
  Hosts** entries, configure each `ssh.known_hosts_path` locally first. The
  root (config or data) and relative path must match the backup. Import
  refuses a mismatch before applying files. Review warnings for skipped paths.
- With [[platform keys|Advanced-Configuration#platform-ssh-keys]], set
  `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` on the UI as well as Admin. Prefer
  `ssh.key_id` over paths. Verify the preselected key's fingerprint in
  **Check setup**. Credentials supplied only to the UI cannot be used by
  Admin for QuantaStor HA discovery.
- Check the scheduler's last report under **Backups** after a restart.
  Admin edits `config.yaml`, not scheduler environment overrides. For segmented
  history, share `SCHEDULED_BACKUP_STATUS_FILE` and schedule FULL backups
  including `history_db`. Two intervals after cleanup first waits for a usable
  backup, History can report `degraded` without authorizing cleanup.

For [v0.24.6](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_NOTES_0.24.6.md):

- **QuantaStor:** After upgrading to v0.24.6, rerun **Set up the user** on each
  node. Confirm that each node shows SMART counters for encrypted bays. We
  verified the encrypted multipath SMART path with synthetic sysfs fixtures and
  list-only sudo tests. We have not yet tested it on QuantaStor hardware. If you
  restrict SSH commands, allow the read-only sysfs lookup without sudo. See
  `SmartMapLookup` in `app/services/quantastor_smart.py` for the command. Only
  the trailing mapper paths change from disk to disk.
- **Linux and QuantaStor:** With sudo older than 1.9.10 or an unrecognized
  version, setup installs exact per-device rules. **Check setup** shows the
  mode. Exact mode grants SMART access only for installed `smartctl` binaries.
  The 4,096-rule limit still applies. Rerun setup on each affected node after
  adding or replacing disks, changing physical paths or `smartctl` locations, or
  upgrading sudo. Mapper renumbering alone needs no new grants. Regex grants for
  sudo 1.9.10 and newer are unchanged. See
  [[SSH setup and sudo|SSH-Setup-and-Sudo]].
- For an unparseable or conflicting WWN, QuantaStor uses the SCSI ID for the
  LUN if the SCSI ID is usable.
  Expect one logged identity change if the old Persistent ID was a placeholder
  WWN. A placeholder slot LUN no longer blocks valid SMART data on any platform.
- **SATA/ATA disks on every platform:** If `smartctl` JSON omits
  `logical_unit_id`, the app now derives a LUN from a valid NAA-5 `wwn` object
  and compares it with the bay's expected LUN. It rejects mismatched SMART
  readings and marks the ID unread for malformed or non-NAA-5 `wwn` objects. If
  SMART data disappears after upgrading, compare the disk's WWN with the bay's
  LUN and report any mismatch. A synthetic LUN assigned by an HBA can
  differ from the ATA WWN, in which case the reading is rejected.
- **Docker:** Maintenance that pauses services now refuses to run unless at
  least one of `ADMIN_CONTAINER_UI_NAME`, `ADMIN_CONTAINER_HISTORY_NAME` or
  `ADMIN_CONTAINER_ADMIN_NAME` matches a container in Docker's inventory.
  Stopped containers count as matches. Only running targets are paused. A UI
  or History name that doesn't match is treated as not running, so that
  service keeps running during maintenance. Check these names if you renamed
  containers.
- **Kubernetes:** A mounted Docker socket no longer enables controls unless you
  set `ADMIN_RUNTIME=docker`. Set `ADMIN_AUTO_STOP_SECONDS=0` to avoid restart
  loops. Admin checks services in the same pod by default. For separate pods,
  override the `ADMIN_CONTAINER_*_LIVEZ_URL`
  [[health URLs|Admin-UI-and-System-Setup#runtime-control]].
- **Maintenance targets:** Don't set `ADMIN_CLEAN_BACKUP_TARGETS_JSON` to an
  empty list (`[]`). In v0.24.6 that selected every managed container,
  including Admin itself, so a backup or restore that stops services could
  stop Admin during the operation. This predates v0.24.6 (#1878). Leave the
  setting unset for the default `["ui","history"]`, or list the services to
  pause.
- For platform SSH keys, set `KEY_LIBRARY_EXTERNAL_DIR` (public keys in Admin)
  and `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` (private keys only in the UI) on Admin
  and restart it. Keep the directories separate from each other and from managed
  keys. Use regular public key files. Admin skips symlinks, including those in
  projected Kubernetes Secret volumes. Leave both settings unset for managed
  keys only. See the
  [[Admin key setup example|Admin-UI-and-System-Setup#kubernetes-and-secret-stores]].
- With the platform key picker enabled, Admin refuses typed platform paths for
  account setup. Choose **Use an existing key** instead. For SSH from Admin
  itself, including QuantaStor HA node discovery and ESXi host preparation, use
  **Password only (no key)**. Switch back to the platform key before saving.
  Admin keeps an inherited key path on unrelated edits.
- The UI no longer reports `degraded` for a readable, read-only `known_hosts`
  file when every enabled SSH system sharing it uses strict checking. Create the
  file and verify the pins before mounting it read-only. Automatic pinning needs
  UI write access. **Trust this host key** needs Admin write access to the
  folder.
- If the configured `known_hosts` path points to a directory, a dangling symlink
  or another non-regular file, UI `/healthz` now reports `down` (HTTP 503) with
  or without strict checking. Check the bind mount and point
  `ssh.known_hosts_path` or `SSH_KNOWN_HOSTS_PATH` at a regular file.

For [v0.24.5](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_NOTES_0.24.5.md):

- Allow `POST /api/admin/ssh-keys/trust-host` if anything in front of Admin
  allows only listed routes.
- Account setup no longer trusts a new SSH host key on first use. Run
  **Check setup** for each host, port, extra host and HA node. Verify any new
  fingerprint through a trusted channel, then choose **Trust this host key**.
  A changed key blocks setup until you verify it and choose **Replace the saved
  host key**. Do not replace an unexplained change.
- On Linux and QuantaStor, **Check setup** lists other direct sudo grants for
  the service account. The opt-in **Remove other sudo grants for this user**
  moves dedicated single-user files to a root-only directory under
  `/var/lib/truenas-jbod-ui/sudo-removed/` on the host. Review mixed files,
  deny rules and `/etc/sudoers` separately, and check
  `sudo -l -U <service user>` for group and alias grants behind the summary.
- **Check setup** and setup refuse accounts that are not dedicated service
  accounts: on Linux and QuantaStor, UID 0, members of `sudo`, `wheel` or
  `admin`, or accounts with `ALL` grants; on TrueNAS CORE, built-in, non-local
  or `wheel` accounts, accounts whose primary group has sudo enabled, and
  accounts with password-required or unrestricted sudo. On TrueNAS, setup
  replaces known older passwordless commands when it installs sudo rules;
  **Check setup** and setup refuse any other passwordless commands (including
  older ones when sudo rules are not installed), naming them so you can clear
  them in the user editor.
- The main UI allows four new SSH connection attempts per host in any rolling
  two minutes (`APP_SSH_CONNECT_LIMIT_PER_120S`, 3 to 120) and, on Linux, two
  TCP SYN retries with a 2.5-second connect wait (`APP_SSH_SYN_RETRIES`, 1 or
  2). Check the source address before tuning an IPS
  **ET SCAN Potential SSH Scan** alert.
- History reports `degraded` while a FULL backup holds its storage and fails
  readiness after `HISTORY_READINESS_BUSY_GRACE_SECONDS` (default 900). An
  older Compose file does not forward that setting; add it under
  `enclosure-history` `environment:` if you keep yours and need a different
  value.

For [v0.24.4](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_NOTES_0.24.4.md),
allow `POST /api/admin/system-setup/preflight` if anything in front of Admin
allows only listed routes. On Linux and QuantaStor hosts with sudo older than
1.9.10, or a version setup cannot recognize (**Check setup** shows the mode),
run account setup again after adding or replacing disks or changing device
paths, on each affected node. After moving from a hand-made sudo setup, check
`sudo -l -U <service user>` and remove leftover hand-made grants from the sudo
include directory and `/etc/sudoers`; keep `truenas-jbod-ui-<service user>`,
which setup manages.

For [v0.24.3](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_NOTES_0.24.3.md),
review the TrueNAS SCALE account-setup requirements before upgrading a v0.24.2
installation: create a dedicated local service account before running Admin's
account setup, and review the command preview before installing rules.

For [v0.24.2](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_NOTES_0.24.2.md),
review the container security package updates, non-root helper procedure, and
regular-file scheduler requirements before upgrading a v0.24.1 installation.

For [v0.24.1](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_NOTES_0.24.1.md),
review the FULL backup limits, SSH bootstrap requirements, and Compose profiles
before upgrading a v0.24.0 installation.

For [v0.24.0](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_NOTES_0.24.0.md),
review the writer-fence mount, `APP_SERVICE_ROLE` and the backup-format change
before upgrading a v0.23.x installation. The release notes list which custom
settings and older backups need attention. The latest *published* release is
listed on the [releases page](https://github.com/gcs8/truenas-jbod-ui/releases).
Record what you are running now, so you can go back:

```bash
docker compose images
```

Take a backup right before you upgrade, and keep it until you are sure you will
not roll back. It is the only way back if a release changes the history
database in a way the older release cannot read (see
[[Roll back after an incompatible history change|History-Maintenance-and-Recovery#roll-back-after-an-incompatible-history-change]]).
Either:

- if you run the backup scheduler, open **Backups** in the admin UI, press
  **Back up now** on the full backup, then **Keep** on the new copy so cleanup
  never deletes it. Check which groups it contains. A scheduled Full backup
  from v0.24.10 omits SSH keys, TLS trust and known hosts. Use a manual
  encrypted FULL export with those groups selected to include them; or
- stop the stack with `COMPOSE_PROFILES='*' docker compose down` using your usual Compose files.
  Stop any other writers before copying `config`, `data` and `history`.

Also keep your `.env` and every Compose file you start the stack with. The
history service's own daily copy under `./history/backups` can be up to a day
old, so do not rely on it alone.

## Move to a new release

A normal upgrade changes only the image pin:

1. In the deployment folder, set `JBOD_UI_IMAGE` in `.env` to the new tag or
   digest.
2. Run `docker compose pull` and `docker compose up -d` with the same ordered
   `-f` files. Keep your selected `COMPOSE_PROFILES` in `.env`.
3. Check `docker compose ps` and each enabled service's `/healthz`.

Keep your existing Compose files. Do not use `down` for a normal update, and
do not download a replacement Compose file. The full steps are in
[[Docker and GHCR Deployment|Docker-and-GHCR-Deployment#update]].

For a controlled, digest-pinned update with an automatic rollback receipt, use
`scripts/update_immutable_deployment.py` from the
[immutable GHCR deployment runbook](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/IMMUTABLE_GHCR_DEPLOYMENT.md).
When a reviewed release also replaces the shipped Compose file
(`--replace-compose`), name your own overlay, such as `compose.override.yaml`,
with `--keep-overlay` so it stays in the chain. A kept overlay may set only
`restart` (`no`, `always`, `on-failure[:N]` or `unless-stopped`) on services
the shipped files define, nothing else: environment, ports, labels, logging,
resource limits and every other setting are refused, and there is no flag to
allow them. Setting `restart: always` or `unless-stopped` on the admin service
undoes an auto-stop timer, because Docker starts it again after it exits. The deployment directory, `.env` and every Compose file must be
owned by root or the user running the helper and not writable by group or
others, and every directory from / down to the deployment must be owned by
root and not writable by group or others, so keep the deployment under a
directory such as `/opt` or `/srv`, not `/tmp` or a home directory. If the UI
or admin service is published only on the host's LAN address, its health and
retention URLs may use that published address and port instead of loopback.

## History

A normal upgrade needs nothing: the history service migrates its database when
it starts with the new image, and the next start finishes an interrupted
migration. Two cases need attention before you rely on the data:

- If `/healthz` or the history log reports a recovery it could not finish,
  follow [[History Maintenance and Recovery|History-Maintenance-and-Recovery]]
  with your backup instead of deleting files.
- If the log says the database was unreadable and was moved aside, the original
  file is kept; recover it from the same page before new collection builds on
  an empty database.

If you still start history with the v0.22.2 Compose file and set
`HISTORY_BIND_ADDRESS` to anything other than `127.0.0.1`, add the small
`docker-compose.history-bind.yml` overlay described in the
[history Compose migration](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/HISTORY_COMPOSE_MIGRATION.md).
The old file does not tell the newer history service which address it is
published on, and an image-only update cannot fix that.

Segmented history is an advanced opt-in. Ignore its tools unless you set
`HISTORY_SEGMENT_CATALOG_PATH` yourself.

## Admin UI

Existing installations stay unpinned after upgrading; upgrading never turns
certificate pinning on by itself. To opt in for a self-signed appliance
certificate, open Admin, choose **Show certificate**, compare its SHA-256
fingerprint on the box itself, choose **Pin this certificate**, enter the API
key or password again, and save. For
HA pairs, use **Add for other controller** after inspecting the second node.

Reload any admin page that was open before the upgrade: an older page can show
a clean-up whose answer did not arrive as "Deleted 0 copies."

From v0.24.9 the Compose files keep Admin running; until v0.24.8 they stopped it
after an hour. What you get depends on your files:

- `ADMIN_AUTO_STOP_SECONDS` is set in `.env`: nothing changes. An `.env` copied
  from an older `.env.example` has `3600`; set `0` to keep Admin running.
- It isn't set and you take the new Compose file: Admin keeps running. To get
  the timer back, set `ADMIN_AUTO_STOP_SECONDS=3600`.
- It isn't set and you keep the old Compose file: Admin still stops after an
  hour. Set `0` to keep it running.

After a change, run `docker compose up -d --force-recreate enclosure-admin`.

Admin has no login by default, so anyone who can reach its port can use it
while it runs. If more people than its operators can reach it, restrict the
port, set the timer or turn on
[[Basic sign-in|Admin-UI-and-System-Setup#optional-authentication]].

A plain `docker compose up -d` starts Admin if `admin` is in `COMPOSE_PROFILES`.
For a one-time session, leave it out and start it by name:

```bash
docker compose up -d enclosure-admin
```

## Optional hardening

On current `main`, the base Compose file is root-compatible. Adding the optional
`docker-compose.nonroot.yml` overlay is a separate change, not part of an image
update. See
[[Docker and GHCR Deployment|Docker-and-GHCR-Deployment#optional-container-hardening]]
and [[Troubleshooting]] for the one-time ownership step.

Unlike the `v0.23.0` tag, this is a post-release Compose migration. The v0.23.0
base `docker-compose.yml` already ran the UI and history services non-root with
read-only image filesystems, so that tagged base file required ownership
preparation even without the overlay. Keep the Compose files that belong to the
release you installed; do not apply current `main` defaults retroactively to a
tagged deployment.

## What is tested

Every pull request runs the upgrades below in CI, on a disposable Linux Docker
host with synthetic data. Anything not in this table has not been tested, so
treat it as unverified, not as broken.

| Area | Tested | Not tested yet |
| --- | --- | --- |
| Docker host | Linux, Docker Engine with Compose v2, `linux/amd64` image | Docker Desktop, other architectures, rootless Docker |
| Local state | Bind mounts on a local POSIX filesystem, owned by root; or, with the hardening overlay, prepared for uid 10001 before the first start. For an existing installation follow [[Troubleshooting]]. The history directory mounted read-only (`--scenario readonly-state`), or full with no free inodes on a small disposable `tmpfs` (`--scenario enospc-state`), when the new release starts: history refuses with HTTP 503 while both processes stay up, with no restarts and no change to history bytes, config or mappings | Network filesystems; a read-only or full config or UI data directory; a full disk that runs out of data blocks rather than inodes |
| Services | Main UI and history on the published base Compose file, and on the base file plus `docker-compose.nonroot.yml`. At the upgrade, `--scenario unavailable-backup-storage` adds a new candidate backup scheduler (v0.22.2 has none) with one filesystem backup target through a test-only Compose overlay. That overlay differs from the published `enclosure-backup-scheduler` service: a different passphrase path, a 1g memory limit, directory modes `0755`/`2750` against the documented `0700`/`2770`, and no profile. `--scenario admin-during-upgrade` starts the admin service on v0.22.2 with `docker compose up -d enclosure-admin` (loopback only, default no-login mode), then updates with `COMPOSE_PROFILES=history,admin` in `.env` and plain `pull` and `up -d`: the admin container is recreated on the new image, healthy with no restarts, its API reports the same systems and config, mapping and history paths and the seeded history rows, and `config.yaml` and the mappings file keep their exact bytes. On a deployment that never started admin, the plain update leaves no admin container | The admin service with Basic authentication or the hardened overlay, across its auto-stop, during its write actions (setup, restore, runtime controls), and rollback with the admin service running; the published backup scheduler's upgrade path; NFS, SMB, S3, SFTP and FTP backup targets |
| Upgrade path | v0.22.2 to the current build: change `JBOD_UI_IMAGE`, then `pull` and `up -d`, with the same `-f` files each time | Releases before v0.22.2, skipping several releases |
| After upgrading | Both containers healthy with no restarts; the new version and revision are reported; bay mappings, history rows and `config.yaml` unchanged; database integrity and schema compatibility checks pass; the report says `schema_transition=none` because the table layout and logical schema-version marker remain unchanged, while startup adds chronological indexes to the hot database; a v0.22.2 segmented catalog keeps the exact generation, catalog bytes and referenced segment bytes; no change of file ownership, and hardened services still run as uid 10001 | Large (multi-GiB) history databases, many enclosures, production-scale index construction time and headroom |
| Rollback | Pin back to v0.22.2 with the same two commands, on base, hardened and segmented-history deployments; the older release starts and reads what the newer one wrote | Rollback across a history schema change |
| Recovery | The new history container killed (`SIGKILL`) inside each schema-initialization step on v0.22.2 data, one after another; the next `up -d` comes up healthy with no restarts, integrity check `ok`, no rows lost, nothing quarantined, and the same database an uninterrupted start produces. After the read-only or full history fault is removed by hand, the same release opens the retained history with integrity check `ok` and no rows lost | A killed restore, a killed data backfill at runtime (v0.22.2 data needs none; see below), an encrypted restore on a clean host |

The checks are `scripts/run_image_upgrade_smoke.py`: the base upgrade runs in
the `Image-only upgrade smoke` CI job, and `--scenario hardened`,
`--scenario interrupted-migration`, `--scenario segmented-catalog`,
`--scenario readonly-state`, `--scenario enospc-state`,
`--scenario unavailable-backup-storage` and `--scenario admin-during-upgrade`
run as separate steps of the `Hardened, interrupted and segmented upgrade
smoke` job. The admin run compares `config.yaml` and the mappings file byte for
byte, but history by its rows, not its file bytes, because the new release adds
its indexes to the database when it starts. The
unavailable-backup-storage run uses that test-only scheduler overlay, not the
published service. It proves the shipped copy once, makes the target
root not a directory through the existing bind mount, and requires the
scheduler's own visible refusal: the status file names the target and the
failure class, the local archive keeps the artifact, and the scheduler never
restarts over 20 seconds. After that observation the operator restores the
root, and the next backup ships byte-identically by readback. An artifact
built while the target is unavailable is never shipped later: the scheduler
copies an archive to its targets only when it builds it, with no backfill, so
that artifact stays local-only.
The segmented run uses v0.22.2's own migration module and reader, captures the
catalog generation plus exact catalog and segment digests, and requires the
same identity and combined history view after upgrade and rollback. v0.22.2
already has the current table layout and logical schema-version marker, so
the image-upgrade run checks that the candidate accepts and preserves them.
Startup adds five chronological indexes to the hot database: three from the
schema SQL and two disk-identity chronological indexes from startup's identity
index step. The two nonchronological identity indexes already exist in a
database started by v0.22.2; a released-SQL-only fixture also gains those two.
The real `HistoryStore` constructor test checks this complete delta, released
definitions and rows, unchanged logical schema version, and idempotent restart.
On a hot database with more than 250,000 history rows, startup defers the
missing indexes so the service answers its healthcheck first; the collector
then builds them one at a time before it collects, and history reads use the
older, slower path until they finish (#910). On shutdown the collector asks
SQLite to interrupt an in-flight deferred index build, waits for its connection
to close, and does not start another index or collection pass. The interrupted
index rolls back atomically; completed indexes remain and the next start builds
only the missing ones (#988). Cancellation is checked before execution and
every 1,000 SQLite VM instructions. SQLite writer-lock waits keep their existing
five-second timeout. This does not impose a wall-clock bound on stalled storage
I/O or rollback, and production-scale Docker shutdown timing remains unqualified.
Compose stop-grace settings are unchanged.
Index builds, inline or deferred, sort through SQLite temporary files with a
bounded cache instead of in memory, so their memory no longer grows with the
table (#1092). The temporary files go to a private `.sqlite-tmp` folder on the
history volume (`./history/.sqlite-tmp`, mode `0700`), which the history
service creates and empties of stale files at startup whatever `TMPDIR` the
Compose file sets, so an older or hardened Compose file with a tmpfs `/tmp` no
longer puts them in memory. An operator-set `SQLITE_TMPDIR` still wins. Backups
and exports never include the folder (#1094). If a deferred build fills
the volume, SQLite rolls it back and deletes its temporary files, the service
returns the build's WAL space with a checkpoint, logs the free space, reports
degraded ("waiting for free disk space"), keeps collecting, and retries the
build every five minutes (#1093). Before each deferred build it also refuses,
with the same status and retry, a build that cannot fit even if every index
record had the smallest size SQLite can store. That pre-flight counts the
table's rows itself and samples nothing, so it never refuses a build that
would fit. A startup upgrade that fills the volume (for example, an imported
backup too large for the disk) stops with a message naming the volume and
roughly how much free space it needs; the database is unchanged, and the
service starts once space is freed. Startup recounts a stored row counter
above its table's id range, and a restore recounts the backup's row counters. While an index builds, `/api/history/overview?exact_counts=true`
answers with the tracked totals, no per-scope activity counts, and
`counts_deferred_reason` set. With segmented history, the default overview and
the deferred totals read the hot database's tracked counts and the segment row
counts recorded when the catalog was verified, without scanning.
A 2-million-row synthetic
database took 14.6 seconds to start without the deferral; production's
4-million-row database took 58.7 seconds, past the healthcheck.
Executing the schema SQL alone does not qualify startup. Existing immutable
segments retain their exact bytes without reindexing and their older query path;
newly sealed segments include the indexes. Index construction time and disk
headroom on production-scale databases remain unqualified.
It does not exercise a schema transition. The interrupted run kills each
migration-capable startup seam while it is idempotent on this input; the next
start must open the same database as an uninterrupted start.

Separately, `tests/test_history_released_schema_upgrades.py` upgrades synthetic
history databases built from the exact released schemas of v0.8.0, v0.21.2 and
v0.22.2 (v0.23.0 has the same schema as v0.22.2). The tests check row contents,
disk identity keys, the row counters and the SQLite integrity check. They kill
the upgrade after each startup migration step and prove the next start
finishes it. They also refuse a database stamped newer than this build without
changing it. Those kills land inside the data backfill that older databases
need. That covers the history database schema only, not a full container
upgrade from those releases.

Every history schema change so far only adds columns, indexes and tables, so
the previous release can still open an upgraded database. If a future release
makes a change the previous release cannot read, its upgrade notes will say so,
and rolling back means restoring the backup taken before the upgrade. Anything
recorded after the upgrade is lost. There are no down-migrations. See
[[Roll back after an incompatible history change|History-Maintenance-and-Recovery#roll-back-after-an-incompatible-history-change]].

Windows hosts, including Docker Desktop, are best-effort. CI does not run the
app or its tests on Windows.

### Synthetic clean-host recovery driver

`scripts/run_image_upgrade_smoke.py --scenario clean-host-restore` adds a
manual qualification cell. It is not included in the CI jobs above, and its
Docker/image run remains unverified. Source tests do not change the recovery
row of the table or establish support, scale, promotion or human acceptance.

On an explicitly admitted exclusive disposable Linux Docker host, the driver
uses the existing v0.22.2 Compose and synthetic seed contracts. The predecessor
exports encrypted `7z` through Admin. The driver tears down its resources,
checks container/network/volume absence, and removes its entire installation
before creating a separate target from current Compose. The target starts
with different bootstrap config and no predecessor mappings or history.
Its current Admin inspect/import API requires the encrypted-mode inspection
receipt. Config and mapping bytes, history counts and logical disk identity,
integrity, history API reads, health, image/revision and restart survival are
checked. SQLite file-byte equality is not promised across snapshot/restore.

Inputs are the encrypted archive, its separate synthetic operator key input,
the public bootstrap fixture and current Compose/image/version information.
The original installation is not a recovery input. This cell uses legacy
`7z`, which the predecessor can export, not a claim that v0.22.2 exports the
new encrypted FULL stream format. Offline tests separately exercise the real
current `tar.zst.enc` exporter/importer without an original source tree.
The key input is separate from the archive and is not printed. This fixture
does not choose a password manager, recovery-key custody/loss policy or human
sign-off process. An independent docs-only walkthrough remains unverified.

After separate runtime admission, use the existing image-smoke arguments with
`--scenario clean-host-restore --disposable-clean-host-restore` and a new
`--root "$TMPDIR/jbod-clean-host-<unique-run>"`. The root must be absent,
below the selected scratch directory and free of symlink ancestors. Its name is
the Compose project name, so after the prefix use only lowercase letters,
digits, `-` and `_`; the driver refuses any other name before it creates
anything. Both the predecessor and the current install use Basic admin
authentication with the documented `APP_PUBLIC_ORIGIN` and
`ADMIN_PUBLIC_ORIGIN` set to the loopback ports below. Use
`tests/fixtures/compose/v0.22.2.yml` and
`tests/fixtures/ci-smoke-config.yaml` unchanged, the pinned predecessor image
from CI, and the admitted exact candidate image and OCI revision. The driver
uses only the local Docker socket and an empty task-owned Docker client config.
Reserve ports 18180, 18181 and 18182 and the existing JBOD container names.
Do not run on a shared or production daemon. No workflow or registry
publication is added by this driver.

Success removes task runtime resources and files. Any scenario failure,
teardown failure, residual resource or unknown census retains recovery files
and runtime configuration for diagnosis. A failure prints the failed check and
the failure it replaced, with the key input and the synthetic admin credential
redacted. Never replace an existing root or
erase retained recovery material merely to retry.

## Rolling back a release

Set `JBOD_UI_IMAGE` back to the recorded tag or digest and run the same `pull`
and `up -d`. Durable data is not rolled back with the image; see
[[Rolling back a release|Docker-and-GHCR-Deployment#rolling-back-a-release]]
for what that means for history.
