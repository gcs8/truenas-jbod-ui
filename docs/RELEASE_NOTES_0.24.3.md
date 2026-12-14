# Release Notes - v0.24.3

This stable patch fixes service-account setup on TrueNAS SCALE, stops Admin validation errors from returning submitted values, and carries three smaller reliability fixes.

## Highlights

- **TrueNAS SCALE account setup.** Admin's command-limited sudo setup now works on TrueNAS SCALE. SCALE rebuilds its sudoers file from the middleware and has no included directory, so Admin now looks up an existing local service account, installs its passwordless command list through the middleware, and reads it back to verify the exact list. Optional identify-light and disk-sync rules can be added and removed the same way. CORE, Linux and QuantaStor setup are unchanged. Refs #1793.
- **Admin validation errors.** When an Admin request fails validation, the error still names the field and explains what to correct, but no longer returns the submitted value. Passwords, API keys and other request data stay out of the response; each error now carries only its field location, type and message. Refs #1808.
- **TrueNAS CORE Storage Fabric reads.** Overlapping `mprutil` and `mpsutil` reads from separate SSH sessions in the same service to the same CORE host no longer fail with "Device busy". Refs #1778.
- **History backups and Connections maps.** History backup snapshots and migration quarantine work when private directories inherit setgid from their parent, and the 60-bay top-loader Connections maps no longer clip or overlap bay numbers. Refs #1780, #1781.

## Before upgrading from v0.24.2

1. Record the current image digest and take a verified encrypted FULL backup before updating. Keep your existing Compose files, overlays, and writer fence.
2. If you use Admin's account setup on TrueNAS SCALE, create a dedicated local service account in the TrueNAS UI first, with its home under `/mnt` or `/home`. Admin refuses a missing, built-in or immutable account, the UID 950 administrator (`truenas_admin`), members of `builtin_administrators`, and accounts that already have password-required sudo commands or passwordless commands outside the app's policy. On an eligible account, installing rules replaces the passwordless command list with the previewed policy, so review the preview first. Refs #1793.

For upgrades from older releases, read the [v0.24.2 notes](archive/RELEASE_NOTES_0.24.2.md), [v0.24.1 notes](archive/RELEASE_NOTES_0.24.1.md), [v0.24.0 notes](RELEASE_NOTES_0.24.0.md), and [Upgrading](https://github.com/gcs8/truenas-jbod-ui/wiki/Upgrading). See the [changelog](../CHANGELOG.md) for the full change list.
