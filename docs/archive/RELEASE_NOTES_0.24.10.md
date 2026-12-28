# Release Notes - v0.24.10

A small bug-fix release. It tightens scrubbing in shared copies, warns when backups stop or a hand-assigned bay disagrees with the shelf, makes risky actions and Admin safer, and improves QuantaStor SSH reads, BMC locate lights, and segmented History restores.

## If you shared files

Redacted snapshot exports (**Redact sensitive IDs**) made by v0.24.9 and earlier can still contain real serial numbers and disk IDs, including in lower case, ESXi and StorCLI details, replaced-disk history, and QuantaStor node names. Debug bundles made with **Remove passwords and keys** by v0.24.9 and earlier can contain passwords that were typed into saved SSH commands.

Files saved earlier do not change. Treat them as containing those values, change any password typed into a saved SSH command, and make a new copy after updating.

v0.24.10 fixes both (#2149): redacted snapshots mask those identifiers without changing the shelf drawing, and debug bundles show only the program name of a saved SSH command (such as `REDACTED-COMMAND (zpool)`) and alias saved hosts, users, and paths. Still inspect any file before sharing.

## Not tried by hand on real hardware

Nobody has pressed a locate light, pulled a disk or set up an account on a real server with this version. It has only read from real systems: TrueNAS CORE, TrueNAS SCALE, a Linux server, UniFi UNVR and UNVR Pro, QuantaStor, and an ESXi host without StorCLI. It has not read from an ESXi host with StorCLI, a server's BMC or Proxmox.

Always compare the serial number on the disk with the page before you pull a drive.

## Before you update

- **Admin cannot be shown inside another page any more.** Link to Admin in its own tab instead of embedding it (#2155). The main page can still be embedded; inside a frame, risky actions use the browser's own confirmation question again, as in v0.24.9 (open the app in its own tab if your browser blocks it) (#2157).
- **Large requests and imports are refused.** Requests and bay-assignment imports far above any real size are refused, and the error names the limit (#2155).
- **Linux and QuantaStor account setup.** Setup installs the SSH key as the service account. If the account's home folder is missing or root-owned below a group-writable folder (for example `/usr/local` on Debian), setup refuses (#2149). Create the home folder for the account first or move it under a root-owned folder such as `/home`. Existing accounts keep working.
- **Missed nightly full backups.** After two missed runs (plus a short schedule margin), health on the main page, Admin, and the Backups page turns yellow and reports **Full backup is late** (#2153). One missed night stays quiet.

## What is better

- **Backups and History:** late nightly full backups, failed one-shot full backups, missing backup reports (named with what to do), and having no usable backup with History left are reported clearly; schedules recover after clock jumps; unfinished files from killed full backups are removed after a day without touching finished backups (#2153). Admin restores segmented History directly over a damaged database while keeping the damaged files and logs as `*.damaged-before-restore-*`, exports single shelves with hundreds of bays, and loads restored History with unusual row numbers (#2155).
- **Bays, lights, and shelves:** hand-assigned bays that disagree with the shelf show a warning naming both disks, and replace a duplicate when the bay clearly reports a different disk shown nowhere else on the shelf (#2143). BMC locate lights check the bay position before lighting and refuse if uncertain, while turning off always works (#2155). Shelf pages and bookmarks return on their own after a host outage (#2153). QuantaStor SSH reads wait for closing channels and run six at a time instead of eight, reducing missing disk details (#2139).
- **Admin and dialogs:** risky dialogs start on **Cancel**, container stops and restarts ask first with impact text, backup messages name actual contents, disabled red buttons look disabled, and QuantaStor **Load nodes** matches saved hosts with ports or URLs (#2155). Admin warns on load if it cannot save at the opened address, explains where `.env` systems live instead of letting you delete them, and stops bringing back an old system when you delete the last one (#2153).
- **Shared copies and setup:** redacted snapshots and debug bundles share one identifier search and run much faster on large shelves; Linux and QuantaStor setup creates missing protected homes and saves copies of replaced root-owned SSH files while showing the path (#2149).

## After the update

1. Check `docker compose ps`, `/healthz`, and Admin's **Backups** page for any new **Full backup is late**, missing report, or no-usable-History notice.
2. Replace any embedded Admin dashboard tile with a plain link, and check that any embedded main page still shows confirmation prompts.
3. Check hand-assigned bays for new disagreement warnings and check QuantaStor disk details.
4. Rotate any password that was in a saved SSH command if you shared a debug bundle from v0.24.9 or earlier.

## Update and going back to v0.24.9

**Updating:** record your current tag and digest (`docker compose images`), make and verify an encrypted FULL backup in Admin, update `JBOD_UI_IMAGE` in `.env`, then run `docker compose pull` and `docker compose up -d`.

**Going back to v0.24.9:** there are no down-migrations. Set `JBOD_UI_IMAGE` back to your recorded v0.24.9 tag or digest, pull and start it, and restore the pre-update FULL backup. v0.24.9 refuses backups made by v0.24.10, so changes since that backup are lost. If you switch back without restoring, the History database and backup catalogue formats are unchanged and v0.24.9 ignores the three extra status-file fields and finished `*.damaged-before-restore-*` files; however, finish any interrupted segmented History restore first because v0.24.9's recovery command does not clear a `*.damaged-before-restore-*.pending` lock on its own. Running v0.24.9 loses the v0.24.10 fixes above (scrubbing, late/failed backup reporting, unfinished-file cleanup, Admin frame blocking, Cancel defaults, BMC bay re-checks, bay-disagreement warnings, shelf-page recovery, and direct damaged segmented restores).

## Known problems

- In rare cases a bay can look healthier than its SMART result, so open the disk's SMART details. [#1960](https://github.com/gcs8/truenas-jbod-ui/issues/1960)
- Storage Fabric still misses rename lockout, SMART timeout handling, and busy retry ([#1950](https://github.com/gcs8/truenas-jbod-ui/issues/1950)); Connections omits shelves reached by two HBAs on SCALE ([#1951](https://github.com/gcs8/truenas-jbod-ui/issues/1951)).
- In a very narrow window, Admin can be slightly wider than the window while it says that saving is blocked at this address. On the main page, red buttons turn blue while you point at them; they do the same as before. Both are fixed in the next version ([#2159](https://github.com/gcs8/truenas-jbod-ui/pull/2159)).
- Other open issues: rare debug-bundle scrubbing edge cases ([#2121](https://github.com/gcs8/truenas-jbod-ui/issues/2121)), interrupted segmented restores still need a server command ([#2106](https://github.com/gcs8/truenas-jbod-ui/issues/2106)), single-file mounts like `config.yaml` cannot be replaced by restore ([#2107](https://github.com/gcs8/truenas-jbod-ui/issues/2107)), no manual button to clear a remembered failed disk ([#2104](https://github.com/gcs8/truenas-jbod-ui/issues/2104), [#2071](https://github.com/gcs8/truenas-jbod-ui/issues/2071)), copying a deleted layout changes bay order ([#2093](https://github.com/gcs8/truenas-jbod-ui/issues/2093)), no Supermicro BMC notice when TrueNAS and shelf disagree ([#2078](https://github.com/gcs8/truenas-jbod-ui/issues/2078)), scheduled full backups omit SSH keys and certificates ([#1966](https://github.com/gcs8/truenas-jbod-ui/issues/1966)), and disk history stops following a disk across pool or platform changes ([#2052](https://github.com/gcs8/truenas-jbod-ui/issues/2052)).

See the [changelog](../../CHANGELOG.md), [Upgrading](https://github.com/gcs8/truenas-jbod-ui/wiki/Upgrading), and the [v0.24.9 notes](../RELEASE_NOTES_0.24.9.md) if you skipped that release.
