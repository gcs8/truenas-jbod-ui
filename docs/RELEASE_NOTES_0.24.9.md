# Release Notes - v0.24.9

This release fixes debug bundle scrubbing, keeps Admin running by default, remembers failed disks across restarts, protects good backups when the History folder goes empty, warns when a restore is interrupted, and adds read-only display and managed Admin modes alongside fixes across Storage Fabric, QuantaStor, ESXi, Proxmox, BMC, SSH, and backups.

**If you created or shared debug bundles with v0.24.7 or v0.24.8:** those versions could leave real disk serial numbers, disk IDs, and device names inside a debug bundle even when **Remove disk serial numbers** was turned on. Treat any bundle you shared from v0.24.7 or v0.24.8 as containing those identifiers. **v0.24.9 fixes this (#2110):** **Remove disk serial numbers** now replaces serial numbers, WWN, LUN and GPT IDs, SAS addresses, and multipath names across every file in the bundle, including replaced-disk history, saved-view settings, notes, and labels. Still look through every bundle before you share it; `debug/README.txt` inside the bundle lists what a search cannot find (for example a serial number written only in a note for a disk the app no longer lists, or short values).

**Nobody has tried the changes by hand on real hardware.** Nobody has pressed a locate light, pinned a certificate, pulled a failed disk or run an account check on a real system.

This version has only read from real systems: TrueNAS CORE, TrueNAS SCALE, a Linux server, UniFi UNVR and UNVR Pro, QuantaStor through its API, and an ESXi host without StorCLI. It has not read from an ESXi host with StorCLI, a server's BMC or Proxmox. Lost History and interrupted restores were tried in real containers with made-up data.

Always compare the serial number on the disk with the page before you pull a drive.

## Read this before you update

### Admin keeps running by default

New Compose files and `.env.example` now set `ADMIN_AUTO_STOP_SECONDS=0`, so Admin no longer stops itself after an hour. Refs #2119, #2051.

What happens on your machine depends on your files:

- **`ADMIN_AUTO_STOP_SECONDS` is already set in your `.env`:** nothing changes. An `.env` copied from an older `.env.example` has `3600`. Change it to `0` to keep Admin running, or leave a number of seconds if you want it to stop by itself.
- **It is not in your `.env`, and you switch to the new Compose file:** Admin now keeps running. Set `ADMIN_AUTO_STOP_SECONDS=3600` in `.env` if you want the one-hour timer back.
- **It is not in your `.env`, and you keep your older Compose file:** Admin still stops after an hour. Set `ADMIN_AUTO_STOP_SECONDS=0` in `.env` to keep it running.

Admin has no login by default, so anyone who can reach port `8082` can change settings, restore backups, and control containers while it runs. Restrict the port, turn on Basic sign-in, or set the auto-stop timer. After editing `.env`, recreate Admin with `docker compose up -d --force-recreate enclosure-admin`.

### New settings for read-only displays and managed installations

Two new environment settings are available for installations whose configuration is managed outside the app. Both are **off by default**, so nothing changes unless you enable them. Older Compose files do not pass these variables into the containers. Refs #1932, #1786, #1863.

- **`UI_READ_ONLY=true` (main UI):** refuses every change on the main UI, even after sign-in, and hides the change buttons and **Refresh Now**. Reading, automatic refresh, and History continue as usual.
- **`ADMIN_CONFIG_SOURCE=managed` (Admin):** refuses settings edits, backup restores, and container start, stop, restart, and pause actions, and tells you that changes must be made outside Admin. Checks, **Trust this host key**, exports that do not pause services, backup jobs, and History maintenance still work, so this is not a read-only Admin; keep its port private.
- Even without `ADMIN_CONFIG_SOURCE=managed`, if Admin cannot write to its settings folder it now names that folder at the top of the page and in the error reply instead of showing a generic server error, and proxy refusals show the proxy's status and text instead of "Invalid JSON response".

### What counts as a failed disk, and keeping failures across restarts

- **More SMART failure texts now count (#2086):** disks whose health text is smartctl's `FAILED!` or a SAS failure prediction (including on QuantaStor and Proxmox) now count in the failed-disk count, Prometheus metrics, and alerts. Before, they could be missed even while the disk page showed the text. The disk page now shows `FAILED` with the original text, and shows `no clear result` for unrecognized texts such as `STANDBY` or `UNKNOWN!`. When a disk is read from two sources, a failure from either source counts.
- **Failed disks survive unread bays and restarts (#2069):** History now remembers each failed disk on disk, so it keeps counting if its bay cannot be read or after History restarts. Before, health returned to OK with 0 failed disks after a restart. A failure ends only when the disk is read healthy, its bay is read empty or holding another disk, or its system is removed. An unclear word such as `STANDBY` no longer clears a failure. Health and a new **Failed disks** line on the History page show when the result was read. A failure that v0.24.8 held only in memory is not carried over until SMART reads the disk again.

### Lost History is detected and its backups stay safe

If the History folder is suddenly empty at startup (for example because a drive or network share was not mounted), History no longer treats it as a new installation and no longer lets backups of the new database replace your good backups. Refs #2088, #2059.

- **What happens by itself:** backups that contain the earlier History, and History's own older copies, stay protected from automatic cleanup until you decide.
- **What you see:** the Backups page, History, and `/healthz` say **"The earlier History is gone"** and name the newest backup that has it.
- **What to do:** if the folder sits on a drive or share, mount it and restart History. Otherwise restore that backup in Admin, or choose **Start over** on the Backups page to continue with the new History and allow normal backup cleanup again.
- **Older Compose files:** Admin and History need the `./backup-status` mount and `SCHEDULED_BACKUP_STATUS_FILE` setting from the current `docker-compose.yml` to see backup status and warn you.

### Interrupted restores are reported, and old work folders are cleaned up

If a restore is cut off halfway (for example by a power cut or killed container), settings and History can be a mix of old and new. Refs #2101, #1967.

- **What you see:** Admin, the main page, and History now say that a restore was interrupted, name the earlier files that were kept, and tell you what to do. History stays closed so nothing is added to the mix, and the app no longer looks like a fresh install.
- **What to do:** usually, restore the same backup again in Admin. With segmented History, if the restore had already begun replacing files, run the recovery command Admin displays on the server.
- **Automatic cleanup:** when Admin or a backup service starts, it removes unencrypted temporary work folders left behind by a killed backup or restore. Folders left by v0.24.8 or older are removed once they are a day old.

### Other behaviour changes to know about

- **QuantaStor (#2089):** failed or damaged QuantaStor API requests no longer turn occupied bays into `Empty`. Affected bays show as `Unknown`, the API chip says `partial`, and a warning names the request. If a request leaves bays incomplete, History waits instead of recording those disks as removed. Allow the API user to read that request in QuantaStor (or turn on SSH for `hwDiskEnum`).
- **Storage Fabric (#2091, #2090):** the healthy status chip now says `STORAGE DATA LOADED` instead of `STORAGE OK` (loading data does not mean disks and cables are healthy), and turns red with the count of critical Topology checks. Normal TrueNAS CORE controller startup messages no longer count as errors, and a disk's **Fault Evidence** no longer shows other disks' errors.
- **Saved views (#2094):** a disabled or hidden saved view no longer takes disks away from a view that is shown. A view that was wrongly empty before will gain its disks after the update, and History will record them as new there.
- **`.env` settings and Compose (#2117, #2116):**
  - `APP_CACHE_TTL` and `APP_REFRESH_INTERVAL` are now commented out in `.env.example`. If you copied the whole file earlier, remove those two lines from your `.env` to get the 60-second appliance-answer cache back and unlock all fields in Admin's Timing panel.
  - If you turned the update check off in `config.yaml`, also set `RELEASE_CHECK_ENABLED=false` in `.env`: History cannot read `config.yaml` and reads only `.env`.
  - All services now read `.env` values the same way (for example, a blank `APP_LOG_LEVEL` no longer stops Admin, History, or a backup job).
  - Both backup jobs now include files moved by `PATH_*` or `APP_CONFIG_PATH` in `.env`, if you update to the new Compose file.
  - `APP_SSH_CONNECT_WAIT_SECONDS` (`app.ssh_connect_wait_seconds`, 1 to 30) is new for slow Linux SSH links.
- **Backups and UI health (#2114, #2122):**
  - If a `filesystem` backup target's folder was on its own disk and later falls back to the app's own disk (for example because the drive was not mounted), the backup scheduler stops copying and cleaning up there and warns on the Backups page and in `/healthz`.
  - When backup status files are configured on the UI (`SCHEDULED_BACKUP_STATUS_FILE`, a custom `BACKUP_ARCHIVE_STATUS_FILE`, or `BACKUP_SCHEDULER_SOCKET`) and are missing or unreadable, UI `/healthz` reports `degraded` (`Backup status unavailable`, HTTP 200) and `/metrics` exposes `truenas_jbod_ui_backup_status_available`.
- **Scripts using the Admin API (#2119, #2117):** if Docker lists neither the main UI nor History under the container names Admin expects, restoring through the Admin API now requires `confirm_unpaused=true`. API errors across the main UI, Admin, and History share `ok`, `detail`, and `request_id`.

- **ESXi without StorCLI (#2115):** the host now counts 0 disks, because the app cannot read any. Before, it counted its bays. The bays stay visible as unknown.
- **Dark Reader (#2133):** the browser extension no longer recolours the pages, which are already dark. Scrollbars, checkboxes and dropdown lists on the main page are dark now too.

## What to check after the update

1. Run `docker compose ps` and check `/healthz` on the main UI (`:8080`), History (`:8081` if enabled), and Admin (`:8082` if running).
2. If you updated your Compose file, check whether Admin is running on port `8082` and confirm your port restrictions, Basic sign-in, or `ADMIN_AUTO_STOP_SECONDS` timer match what you want.
3. Open the **History** page and check the new **Failed disks** line. A disk whose SMART failure text was missed in v0.24.8 can now appear here.
4. On **QuantaStor**, check that the API chip says `OK` (if it stays `partial`, read the warning for the request name).
5. On **Backups** in Admin, check that your newest full backup is readable and that no `filesystem` target reports an unmounted disk.
6. If you use saved views and had disabled or hidden ones, check that your shown views list the disks you expect.

## How to update and how to go back to v0.24.8

### Updating

1. Record the image tag and digest you run now (`docker compose images`).
2. Make a fresh encrypted FULL backup in Admin and verify it can be read. Keep it until you are sure you will not go back.
3. Update `JBOD_UI_IMAGE` in `.env`, then run `docker compose pull` and `docker compose up -d` with your usual `-f` Compose files.

### Going back to v0.24.8

There are no down-migrations. Going back means switching `JBOD_UI_IMAGE` back to your recorded v0.24.8 tag or digest, running `docker compose pull` and `docker compose up -d`, and restoring the encrypted FULL backup you took before the update.

**What is lost when you go back:**

- **Data since the backup:** restoring your v0.24.8 backup loses every History reading, disk event, bay assignment, note, layout, and setting changed since that backup was taken. Backups created by v0.24.9 cannot be restored by v0.24.8 (v0.24.8 refuses backups written by a newer version).
- **If you switch back without restoring:** v0.24.9 does not raise the History database schema version, so v0.24.8 can open the files, but you lose every v0.24.9 protection and feature:
  - Debug bundles go back to leaking real serial numbers even with **Remove disk serial numbers** on.
  - `UI_READ_ONLY` and `ADMIN_CONFIG_SOURCE` are ignored by v0.24.8, so UI edits and Admin controls reopen.
  - Remembered failed disks on unread bays are forgotten again if History restarts, and SMART failure texts like `FAILED!` stop counting as failed disks.
  - Lost-History backup protection is gone (the scheduler treats an empty History as valid History again), unmounted `filesystem` backup target detection is gone, and interrupted-restore notices are not shown.
- **ESXi host prep folder (#2115):** v0.24.9 moves uploaded ESXi packages into `esxi-packages` inside `ADMIN_HOST_PREP_TEMP_DIR`. After going back to v0.24.8 or earlier, remove that `esxi-packages` folder, or v0.24.8 Admin will refuse new ESXi package uploads.
- **Interrupted restore markers (#2101):** finish any interrupted restore before going back. v0.24.8 does not know the `.truenas-jbod-ui-restore-interrupted` files next to `config.yaml` and `history.db`; if you finish a restore under v0.24.8, delete both files afterwards so a later upgrade does not still report the restore as interrupted.

## Known problems

These issues remain open on GitHub and can affect operators:

- Rare edge cases remain when scrubbing disk identifiers in debug bundles (certain field orders, short serial prefixes in custom-formatted notes, binary certificates holding a serial as text, or colliding scrubbed folder/file names); `debug/README.txt` also lists what the search cannot find. [#2121](https://github.com/gcs8/truenas-jbod-ui/issues/2121)
- An interrupted segmented-History restore that had already started replacing files cannot yet be finished or undone inside Admin; run the recovery command Admin displays on the server. [#2106](https://github.com/gcs8/truenas-jbod-ui/issues/2106)
- If a single file such as `config.yaml` is mounted on its own instead of its folder, a restore cannot replace it. Admin now refuses before anything changes and says which folder to mount (#2131). [#2107](https://github.com/gcs8/truenas-jbod-ui/issues/2107)
- There is no button yet to clear a remembered failed disk by hand, for example after a shelf is permanently removed. [#2104](https://github.com/gcs8/truenas-jbod-ui/issues/2104), [#2071](https://github.com/gcs8/truenas-jbod-ui/issues/2071)
- With segmented History, restoring directly over a damaged database can fail. Restart History first, then restore. [#2100](https://github.com/gcs8/truenas-jbod-ui/issues/2100)
- If the app starts before a storage system is up, an open page can keep saying "Requested enclosure is not available for this system." after the host is back. Open the plain address of the app without anything after the host name and port. [#2098](https://github.com/gcs8/truenas-jbod-ui/issues/2098)
- Exporting one enclosure with more than 372 bays fails. [#2095](https://github.com/gcs8/truenas-jbod-ui/issues/2095)
- In Admin, copying a layout that was deleted in another tab saves with another bay order. [#2093](https://github.com/gcs8/truenas-jbod-ui/issues/2093)
- With a Supermicro BMC, there is no notice when TrueNAS and the shelf name different disks for a bay. [#2078](https://github.com/gcs8/truenas-jbod-ui/issues/2078)
- Health stays OK when a full backup turns out to be damaged, even if it is the last one with History; check the Backups page ([#2076](https://github.com/gcs8/truenas-jbod-ui/issues/2076), [#2075](https://github.com/gcs8/truenas-jbod-ui/issues/2075)). UI health can also miss a readable scheduled FULL status file that records a failure ([#1908](https://github.com/gcs8/truenas-jbod-ui/issues/1908)), and the `Backup status unavailable` warning does not yet name which report is missing ([#2108](https://github.com/gcs8/truenas-jbod-ui/issues/2108)).
- Scheduled full backups do not yet include SSH keys and certificates; take an encrypted manual full backup in Admin when you need them. [#1966](https://github.com/gcs8/truenas-jbod-ui/issues/1966)
- Disk history stops following a disk when its pool or platform changes. [#2052](https://github.com/gcs8/truenas-jbod-ui/issues/2052)
- A saved bay assignment still silently overrides what the enclosure reports instead of showing a dispute. [#1957](https://github.com/gcs8/truenas-jbod-ui/issues/1957)
- The Storage Fabric page still misses three fixes the main page has (rename lockout, SMART timeout handling, and busy retry) ([#1950](https://github.com/gcs8/truenas-jbod-ui/issues/1950)), and the Connections panel omits a shelf reached by two HBAs on SCALE ([#1951](https://github.com/gcs8/truenas-jbod-ui/issues/1951)).

## Other fixes

- **Backups and restore:** encrypted `7z` backups no longer fail when a file inside is empty (#2114). Backup cleanup continues with other targets if one target drops its connection, remote downloads keep working on NFS and older ZFS state folders, and deleted-backup metadata no longer grows without bound (#2114). FULL backups now work on SQLite older than 3.43 (such as Debian 12), and a failed backup check no longer calls History damaged (#2120). Admin refuses a restore when the UI or History runs in a container name Admin does not know, and a refused restore no longer spends the backup check (#2119).
- **History:** segmented History returns the newest events and readings even when segment files are out of order or overlap, and long multi-enclosure exports finish cleanly if History is busy (#2083). Scheduled passes no longer skip readings because of tiny start-time drift, the first pass after a restart waits longer for SMART, a second History copy waits up to 30 seconds for the folder lock, segmented History keeps its backup-wait deadline across restarts, and the Admin History card shows why History is degraded (#2120). History also waits up to 3 seconds for a health check's lock instead of discarding a whole pass (#2125).
- **Disk health words:** a disk that UniFi or QuantaStor calls `BAD`, or with a SAS failure prediction, now has a red bay on the main page, in saved views, and in Topology; before, its bay could stay green (#2129).
- **TrueNAS, SSH, and inventory:** TrueNAS request slots no longer leak during long busy spells, and concurrent refreshes of the same shelf share one read (#2079). On TrueNAS CORE, background SMART reads wait for a running inventory read instead of timing out behind it, a timed-out detail call is not repeated at once (#2126), and details already known stay when it times out (#2129). SSH reads and setup share hosts safely, retry busy Admin reads, reconnect dead locate sessions, and name real causes for SMART and SCALE errors (#2116).
- **ESXi, BMC, QuantaStor, and Proxmox:** ESXi bays numbered by the BMC only show the drive matching that bay, hand-assigned ESXi bays show RAID SMART details, ESXi StorCLI uploads no longer block or lose results, and missing StorCLI reports which host and disks are unread (#2115). BMC-numbered bays show as `Unknown` rather than `Empty` when unread, BMC disk totals count occupied bays, and Supermicro BMC web sessions sign out after each operation (#2085). QuantaStor names unread HA nodes and reads saved-view SMART from the owning node (#2089). Proxmox reads up to eight nodes in parallel and skips offline nodes instead of letting one hung node hide the cluster (#2030). Unread Proxmox, QuantaStor, or BMC disks no longer show a green "No disks are reported" banner (#2094).
- **Admin, UI, and Storage Fabric:** Admin keeps each system's drives, shelves, layouts, and secrets separate, fixes saving new systems and System ID copies (#2081), lets you turn certificate pinning off by emptying the certificate file, and keeps unsaved systems from touching a saved system's SSH trust file (#2119). **Check setup** catches more Linux/QuantaStor problems before creating anything, cleans up partial runs on Linux/QuantaStor, and fixes SCALE 23.10 accounts without an SSH key (#2084). Busy SMART replies are no longer cached as readings (#2094). **System Setup** opens `ADMIN_PUBLIC_ORIGIN` when reached through `APP_PUBLIC_ORIGIN` (#2117). Storage Fabric shows measured link errors even when another PHY counter was not read, prints kernel HBA target numbers accurately, loads with a second BMC controller (#2090), and fixes Topology path, expander, and fault checks (#2091). Screen-reader group labels and uncounted History labels were added (#2112).
- **Scripts:** `scripts/update_immutable_deployment.py` recovers untouched containers with prior restarts during rollback, and `scripts/prepare_nonroot_bind_mounts.py` sets `0640` under `config/ssh` and rolls back cleanly on Ctrl-C (#2080).

See the [changelog](../CHANGELOG.md) for every change, and [Upgrading](https://github.com/gcs8/truenas-jbod-ui/wiki/Upgrading) if you come from an older version. The [v0.24.8 notes](RELEASE_NOTES_0.24.8.md) still apply if you skipped that release.
