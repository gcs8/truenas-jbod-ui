# Release Notes - v0.24.1

This stable patch removes the fixed size limits that could prevent large FULL backups from finishing. It also includes updates to storage inventory, setup, and the offline demo.

## Highlights

- **Large FULL backups.** File-backed encrypted export and restore no longer impose a fixed 4 GiB per-member or 6 GiB expanded limit. Restore still checks available space and archive integrity, and `7z` deadlines scale with the size of the data. Refs #1674.
- **Inventory and History.** Unavailable discovery is reported as unavailable, not as an empty enclosure. Missing SMART observations are not recorded as readings. Storage Fabric omits disputed bay and pool links and draws dense graphs with less markup. Refs #1629, #1637, #1650, #1656.
- **Setup.** Verified bootstrap grants are required for SSH/sudo locate-on and TrueNAS disk inventory sync. Select optional services once in `.env` with `COMPOSE_PROFILES`. The offline setup builder creates a release-pinned package for new Linux Docker installations, with an `install.sh` that checks the package and waits for the selected services. The Pages workflow builds, tests, and publishes the builder separately from the saved demo. Refs #1658, #1670, #1671.
- **Read-only inventory and the demo.** Proxmox VE can list cluster member disks without claiming physical bay placement or SAN paths. The offline demo switches between storage systems, shows per-slot M.2 geometry, and makes all five saved Storage Fabric modes available on the CORE top-loader. It leaves uncaptured expander and SES details unread. Identifiers, telemetry, and history are synthetic. Refs #1630, #1661, #1664.

## Late additions

- CI installs the same hash-locked Python dependencies as the container. Source installs pin the compatible telemetry API to prevent request failures. The container's installed package versions and hashes did not change. Refs #1694, #1695.
- The setup installer creates a private unpack directory before extraction. The public demo releases the saved Topology view when Storage Fabric is hidden. These changes require fresh setup and demo checks, not a repeat of the backend restore, performance, snapshot, or test-installation drills. Refs #1684, #1685.

## Before upgrading from v0.24.0

1. Record the current image digest and verify that you have a usable rollback backup. If the previous size limits prevented a FULL export, keep the prior verified backup or a consistent offline copy of the deployment. After upgrading, run and verify a new encrypted FULL backup. The default remains `tar.zst`; explicitly select `7z` when needed for compatibility. Set `BACKUP_MAX_BYTES` only if you want to impose a ceiling. Refs #1674.
2. If you use SSH and sudo for locate-on or TrueNAS disk inventory sync, rerun SSH setup and verify its grants for the configured account and targets. Turning off a light that was already admitted remains available during re-bootstrap. Refs #1658.
3. Keep the existing Compose files, overlays, and writer fence. If you want optional services to start on routine updates, set `COMPOSE_PROFILES` in `.env` and verify the service list with `docker compose config --services`. Leave `admin` out if you only start it when needed. Refs #1670.

For upgrades from older releases, read the [v0.24.0 notes](../RELEASE_NOTES_0.24.0.md) and [Upgrading](https://github.com/gcs8/truenas-jbod-ui/wiki/Upgrading). See the [changelog](../../CHANGELOG.md) for the full change list.
