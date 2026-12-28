# Release Notes - v0.24.11

A green bay now needs a good health report. Finding a disk is not enough. If a bay turns blue after the update and says **Unknown** or **Health not reported**, that is not a new fault. The disk still counts as present. A failed SMART health check turns its bay red.

## Before you pull a disk

**Match the serial number on the disk to the one on the page.** If you cannot confirm the match, stop. On an existing BMC-only system you may see **Bays can shift when you pull or add a disk**. The update leaves your numbering alone. A gap in the list can put the next disk in the wrong place on the drawing.

For fixed bays, choose **New system** in Admin. Do not copy or edit the old entry. Add the same server under an ID you have never used. Select the layout and confirm **First BMC bay number** where asked. Check a known bay with its Locate light and compare both drawings before removing the old entry. Notes, bay assignments, saved views and bay History stay with the old ID. With the right number, a gap no longer moves the other disks (#2174).

## Before you update

Record your image tag or digest. Make and verify an encrypted FULL backup in Admin. Include History, SSH keys, TLS trust and known hosts. Keep the passphrase off the server. Save `.env` and your Compose files separately.

- **Scheduled Full backups.** Existing schedules still leave out SSH keys, TLS trust and known hosts. To include them, open **Backups**, choose **Edit settings**, turn them on and restart the scheduler. If your settings have no backup section yet, new schedules in Admin include them by default. Anyone with the passphrase and an offsite copy could read the private keys. Check which groups the copy actually contains. If a group could not be read, the scheduler leaves it out and tells you. Restore keeps existing host pins and populated SSH and TLS folders (#2169).
- **Backups by hand and debug bundles.** A manual encrypted backup now has **SSH Keys**, **TLS Trust** and **Known Hosts** selected from the start. If one of them can't be read, the backup stops and names it. Clear that group or fix the file access. To turn off encryption, clear all three. Debug bundles never contain them (#2169).
- **Backup folders.** If two destinations name the same folder in different ways, the scheduler refuses the second until you change its folder or disable it. First save a separate copy of anything marked **Keep** only at that destination. If a folder changes during a backup, the local copy stays put. The next run can use the share once it is back (#2170).
- **Admin addresses.** The app ignores an unusable address and tells you which setting to correct. Open **Timing and Admin addresses** in Admin. Enter an HTTP or HTTPS address without a username or password, or tick the box **Remove the saved** address, then choose **Save settings**. Environment settings take precedence. If you adopt the new Compose file, it sets `ADMIN_SERVICE_URL` for Admin as well as the main UI (#2171).

For a normal update, change `JBOD_UI_IMAGE` in `.env`, run `docker compose pull` and `docker compose up -d` with your usual files and profiles, then check `docker compose ps`, `/healthz` and **Backups**.

## Reading a bay after the update

- A fresh SMART pass can turn a blue bay green. It cannot hide a fault reported by the enclosure, controller or pool. An online disk on ESXi has not necessarily passed SMART (#2161, #2162).
- A timeout is not a failed health check. Open the bay to see when the last result was read and why the new read failed. A slow reply used to make NVMe health disappear on TrueNAS CORE. CORE can read it through its API. You do not need to change SSH permissions. History does not count the old reading as a new sample (#2167).
- On TrueNAS, the list of self-test results is now read on its own, about four times a day, when nothing else runs. On a large CORE system it used to block every other request for many seconds with each read, and some disks lost their hourly values in History. Until the list or the disk's own SMART result reports a self-test for that disk, **Last SMART Test** says **not read**. That is not a fault. If you refresh while the list is being read, that refresh can take that much longer (#2182).
- History keeps recording the current temperature of TrueNAS CORE disks when their SMART read fails. On a system with several shelves, every shelf now stays current (#2182).
- The main page, saved views and Storage Fabric show the last reading while they wait for a new one. An offline copy shows what was available when you saved it. A Locate light no longer waits behind the saved view's SMART requests. **More details** stays open in Disk Path when the result arrives (#2162, #2168).
- Long addresses wrap in Admin notices. Red buttons on the main page stay red when you point at them (#2159).

## Going back to v0.24.10

Use your recorded v0.24.10 image and restore the encrypted FULL backup made **before** the update. Later changes are lost. v0.24.10 refuses backups made by v0.24.11.

If you keep the newer files instead, do both checks **before starting v0.24.10**:

1. Remove `backups.full.include_keys` from `config.yaml`. Even `false` stops the old backup scheduler from starting. Neither scheduled Settings nor Full backups will run with that line present.
2. Do not keep a BMC-only entry with a confirmed first bay number. Go back to the old entry. v0.24.10 warns that `first_bmc_bay_number` is unknown and ignores it. Where the layout gives no number, it fills the drawing from the sorted list of reported bays. A gap can shift the disks away from their notes and History.

## What has not been checked on hardware

Nobody tried v0.24.11 by hand on real hardware. A restored test installation read real systems for more than an hour without changing them: bay colours, SMART results, the self-test list and temperatures in History. On a TrueNAS CORE system with NVMe disks no temperature and no hourly value was missing, and a refresh took about 1.5 seconds instead of 26.

Removing and replacing disks, Locate lights, fixed bay numbers on BMC-only systems, backup and restore with keys, changing backup folders and correcting Admin addresses used simulated systems or test folders.

## Known limits

- **Check BMC bay numbers** can report an incomplete list for a certificate or server error. Do not guess the first number. [#2175](https://github.com/gcs8/truenas-jbod-ui/issues/2175)
- A manual encrypted backup names only the first unreadable key group. [#2172](https://github.com/gcs8/truenas-jbod-ui/issues/2172)
- If only the second destination marked a copy **Keep**, changing its folder or disabling it can let the first one delete it. If a share comes back empty during cleanup, the list can say a copy was removed when it is still on the original share. [#2173](https://github.com/gcs8/truenas-jbod-ui/issues/2173)

See the [changelog](../CHANGELOG.md), [Upgrading](https://github.com/gcs8/truenas-jbod-ui/wiki/Upgrading) and the [v0.24.10 notes](RELEASE_NOTES_0.24.10.md).
