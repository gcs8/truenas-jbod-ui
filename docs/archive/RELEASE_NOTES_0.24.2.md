# Release Notes - v0.24.2

This stable patch focuses on security hardening, container Debian package updates, broad backend and UI performance work, and backup, inventory, and locate-light reliability fixes.

## Highlights

- **Security and container packages.** Updated the container's Debian 13 OpenSSL, Zstandard, and glibc packages (`libc6`, `libc-bin`) to patched revisions. Hardened SSH action and admin error responses, POSIX `service_user` validation, ESXi staging confinement, backup target confinement and validation, redacted export identifiers, and bounded no-follow scheduler document reads. Refs #1687, #1688, #1689, #1723, #1764, #1765, #1767.
- **Performance across HTTP, History, backups, and UI.** Added pure-ASGI gzip and inventory ETag caching, optimized unsegmented history scope queries and batched slot writes, streamed TAR-into-Zstd FULL backup export and manifest-first restore without staging an uncompressed `bundle.tar`, parallelized read-only SSH command batches, and accelerated Storage Fabric Topology and history frontend rendering. Refs #1716, #1717, #1718, #1719, #1720, #1721, #1736, #1737, #1740, #1741, #1756.
- **Backup and non-root reliability.** Streamed browser FULL backup uploads, enforced free-space preflight and HTTP 507 reporting on disk-full restores, fenced concurrent backup catalog verify and unpreserve mutations, isolated SMB target connection caches, and replaced recursive `chown` troubleshooting steps with a verified no-follow host helper. Refs #1690, #1709, #1711, #1766.
- **Inventory, parsers, and LED actions.** Fixed ESXi BMC mismatch handling, Linux `sd[a-z]+` recognition, `mprutil` `Unk`/`???` link-rate parsing, SMART SAS PHY selection, history retention UTC-offset rollups and v1 restore count triggers, enclosure identity handling in redacted snapshots, locate-light cleanup and watchdog ordering, and TrueNAS CORE Storage Fabric controller reads that failed when run in parallel. Refs #1686, #1710, #1712, #1713, #1714, #1715, #1757, #1760, #1772.

## Before upgrading from v0.24.1

1. Record the current image digest and take a verified encrypted FULL backup before updating. Keep your existing Compose files, overlays, and writer fence.
2. If you use the optional `docker-compose.nonroot.yml` overlay and need ownership repair, use the verified no-follow host helper procedure in [Troubleshooting](../../wiki/Troubleshooting.md#a-non-root-container-gets-permission-denied) rather than recursive `chown`. Refs #1709, #1766.
3. Ensure configuration and backup-scheduler state files are regular files rather than symlinks or special files, and keep YAML configuration files within the 2 MiB scheduler read bound before restarting the backup scheduler. Refs #1765.

For upgrades from older releases, read the [v0.24.1 notes](RELEASE_NOTES_0.24.1.md), [v0.24.0 notes](../RELEASE_NOTES_0.24.0.md), and [Upgrading](https://github.com/gcs8/truenas-jbod-ui/wiki/Upgrading). See the [changelog](../../CHANGELOG.md) for the full change list.
