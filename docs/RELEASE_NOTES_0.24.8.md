# Release Notes - v0.24.8

This release fixes wrong bay numbers, locate lights at the wrong bay, and backups that were deleted too early. Read the first section before you update. Three of the changes affect how you find a disk before you pull it.

**Don't share debug bundles for now.** A debug bundle can still contain real serial numbers, disk IDs and device names, even if **Remove disk serial numbers** is on. Bundles you have already shared can contain them, too. v0.24.7 has the same fault. Wait until this is fixed.

**Nobody has tried the changes by hand on real hardware.** Nobody has pressed a locate light, looked at a Dell MD1280, pinned a certificate or run the new SCALE account check on a real system.

This version has only read from real systems: TrueNAS CORE, TrueNAS SCALE, a Linux server, UniFi UNVR and UNVR Pro, QuantaStor through its API, and an ESXi host without StorCLI. It has not read from an ESXi host with StorCLI, a server's BMC or Proxmox.

Always compare the serial number on the disk with the page before you pull it.

## Read this before you update

### Some bay numbers go up by one

The page now prints the numbers that are on the chassis. Refs #2067, #2061.

- **You are affected if** you use one of these built-in layouts on TrueNAS CORE, SCALE without SES data, QuantaStor, ESXi or a BMC-only (IPMI) system: Dell MD1280 (both drawers, top or bottom), UniFi UNVR, UNVR Pro, UNVR-G2, UNVR-G2-Pro, ENVR or ENVR-Core.
- **What you see:** an MD1280 that showed bays 00 to 83 now shows 01 to 84. The setting `LAYOUT_SLOT_NUMBER_BASE` at 1 already gave these numbers, so nothing changes there. Generic Linux and UniFi systems and SCALE with SES data showed them before, too.
- **What stays:** no disk moved. Assignments, notes, locate lights and History stay on the same bay. An assignment backup from before the update restores to the same bay.
- **Your own layouts:** a layout with its own `slot_number_base` now prints its own numbers. If it says 0 and `LAYOUT_SLOT_NUMBER_BASE` is 1, its numbers go down by one.
- **Did you relabel the shelf to match the old numbers?** In Admin, load the layout, give it a new ID and name, set **First bay number** to 0, save it and choose the copy as the layout. For the 84-bay MD1280, also empty **Row groups**, or it can't be saved.
- **Scripts:** use `slot` to find a bay. `slot_label` is the printed number and can change.

An earlier bay in the History of a moved disk keeps the number stored at the time if the app doesn't know the layout of that shelf. Refs #2073.

### Drives in a saved view can change places

If a serial number saved in a view differs from the drive's only in upper and lower case, v0.24.7 ignored it. It now counts, so that view can show its drives in another order or show one that was missing. No disk moved. Check the serial number before you pull a drive. Refs #1978.

### The locate light belongs to the bay

With a Supermicro BMC on CORE, SCALE or QuantaStor, the light used to follow the disk that you had assigned to the bay. If that assignment was wrong or old, another bay lit up. The light now always follows the bay. Refs #2062, #2048.

- **You are affected if** you have such a BMC and used assignments to correct wrong bay numbers. The light can now come on at another bay than before. Lights through the TrueNAS API, SES or UniFi already followed the bay.
- **What the page does:** when you press **Identify** and the hardware reports another disk there, or none, a yellow notice says so. If the hardware says nothing about the bay, there is no notice.
- **What to do:** compare the serial number. If you can, correct the numbers in the layout instead of assigning disks to other bays.
- **One exception:** a bay that can't be read and has no other light keeps the light of its assigned disk, as long as nothing contradicts the assignment. The page tells you when you use it.

### TrueNAS SCALE: account setup is stricter

**Check setup** and **Set up the user** now refuse an account that has full administrator rights (`FULL_ADMIN`) or gets sudo commands from one of its groups. Use a separate local account without them. An account that is already set up keeps working. You only notice this when you run the check or the setup again. SCALE releases that don't report roles skip the role check only. Refs #2023.

### Certificate pinning is new and off

You can now lock a CORE, SCALE or QuantaStor system to its exact certificate. The update does not turn this on. Refs #1949.

- **To turn it on:** in Admin choose **Show certificate**, compare the SHA-256 fingerprint on the storage box itself, choose **Pin this certificate**, enter the API key or password again and save.
- **After a renewal** a pinned system refuses to connect until you choose **Show certificate** and **Replace saved certificate**. For the second controller of an HA pair use **Add for other controller**.
- **Don't pin** a certificate from a public CA. It works without that and renews by itself.

### Which backups are kept now

An old backup is only deleted when enough newer ones in the same place contain everything it contains. Before, a few backups without History could push out the last one that had it. Refs #2053, #2066.

- **More backups can stay than your limit says.** Check the free space. The Backups page or the log of the one-shot job says why they stay.
- **One-shot job (`enclosure-backup`):** it reads up to three older archives per run to learn what is in them, so the first runs take longer. It can't read `.7z` archives from before the update, and never deletes them. Move them away by hand when you don't need them.
- **A missing or damaged History database now makes the backup fail.** Before, the job started an empty database and saved that. Your older backups stay. Restore a backup in Admin. If you have none, restart History to start a new database. Segmented History can only be restored. One gap is left: a new, empty History still counts as History for the scheduler, see #2059 under [Known problems](#known-problems). Refs #2032.
- **After the update,** open **Backups** in Admin once and check that the newest full backup contains History.

### Also check

- **Monitoring:** `/healthz` now says `degraded` when an automatic refresh fails. Before, it could stay `ok` with old data. The HTTP status is still 200. Refs #2027.
- **Linux and QuantaStor setup** refuses an account whose sudo rules allow whole directories or use wildcards. Refs #1947.
- **SSH setup** no longer fills in the BMC address as SSH host. Enter the SSH host yourself. Refs #2034.
- **A proxy that filters Admin** must allow `POST /api/admin/system-setup/preflight`. Refs #1946.
- **Scripts that use the Admin API:** send `system_id` with SSH checks if two systems share a host name (#1940). A restore without Docker control needs `confirm_unpaused=true` (#1944).

## How to update and go back

1. Write down the digest of the image you run now.
2. Make an encrypted full backup in Admin and check that it can be read.
3. Update the image.

To go back, start the old image and restore that backup. There is no way to convert data back. Don't go back while a restore is unfinished, which you can tell from a file ending in `.pending` next to the History database: v0.24.7 would start with an empty History. Restore again in Admin first. v0.24.7 ignores a pinned certificate.

## Known problems

These are still open. All of them except #2077 are also in v0.24.7.

- Debug bundles can contain real serial numbers. See the top of this page.
- A failed disk is forgotten when its bay can't be read and History restarts. Health then says OK. [#2063](https://github.com/gcs8/truenas-jbod-ui/issues/2063)
- A disk is not counted as failed if smartctl reports it only as text, such as `FAILED!`. The disk's own page shows the text. [#2072](https://github.com/gcs8/truenas-jbod-ui/issues/2072)
- If the History folder is empty at a start, for example because its drive isn't mounted, the app starts a new History and doesn't say so. After a few nights the backup scheduler has replaced the good backups; the one-shot job keeps them. **Keep a full backup in a place that the app doesn't clean up, and look at the History page after every restart.** If the old readings are gone, turn off the backup scheduler first, then restore. [#2059](https://github.com/gcs8/truenas-jbod-ui/issues/2059)
- A Proxmox node that can't be read says "No disks are reported in this view." in green. [#2070](https://github.com/gcs8/truenas-jbod-ui/issues/2070)
- Health stays OK when a full backup turns out to be damaged, even if it is the last one with History. Check the Backups page. [#2076](https://github.com/gcs8/truenas-jbod-ui/issues/2076), [#2075](https://github.com/gcs8/truenas-jbod-ui/issues/2075)
- An encrypted 7z backup fails if a file in it is empty. Use the default format `tar.zst`. [#2103](https://github.com/gcs8/truenas-jbod-ui/issues/2103)
- With segmented History, a restore directly over a damaged database can fail. Restart History first, then restore. [#2100](https://github.com/gcs8/truenas-jbod-ui/issues/2100)
- If the app starts before a storage system is up, an open page can keep saying "Requested enclosure is not available for this system." after the system is back. Open the plain address of the app, without anything after the host name and port. [#2098](https://github.com/gcs8/truenas-jbod-ui/issues/2098)
- Emptying the certificate file in Admin doesn't turn pinning off, and a system saved as `wss://` can't be pinned. [#2077](https://github.com/gcs8/truenas-jbod-ui/issues/2077)
- With a Supermicro BMC, there is no notice when TrueNAS and the shelf name different disks for a bay. [#2078](https://github.com/gcs8/truenas-jbod-ui/issues/2078)

## Other fixes

- **Disks and bays:** a saved view no longer moves disks up when one disappears (#1978). Every view follows a changed assignment (#2025). The UniFi light check looks at the right bay (#2031). Storage Fabric keeps SMART readings with their own bay (#2024). A bad reply from a BMC no longer hides good bay details (#1975).
- **Restore:** a full backup can be restored over a damaged History database (#2010). History records again by itself afterwards (#2097). Admin makes sure that the main UI and History are stopped first. Where it can't, it asks you (#1944).
- **Backups:** FTP reconnects after a broken download, and S3 sign-in failures are named (#2049). A backup waits for History instead of failing at once (#1934).
- **QuantaStor and ESXi:** more disks keep their identity on QuantaStor (#1930). A missing StorCLI on ESXi is named and doesn't make healthy systems look bad (#1941).
- **Layout editor:** Admin uses the printed bay numbers, also in **Bay names** and **M.2 sizes**, and has a **First bay number** field. Saved names stay on their bay (#2029).
- **Several copies:** two copies of the main UI or History can use one folder without losing changes (#2056).
- **Screens:** 15-column shelves fit at 1600 px, and the remaining-life colours are the right way round (#2028). NVMe cards no longer overlap in narrow windows (#1945).
- **Image:** newer Python base image and libraries (#1920, #1886, #1790).

See the [changelog](../CHANGELOG.md) for every change, and [Upgrading](https://github.com/gcs8/truenas-jbod-ui/wiki/Upgrading) if you come from an older version. The [v0.24.7 notes](RELEASE_NOTES_0.24.7.md) still apply if you skipped that release.
