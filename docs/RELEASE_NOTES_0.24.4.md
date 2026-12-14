# Release Notes - v0.24.4

This stable patch adds a setup check to Admin and fixes service account setup on hosts with older sudo.

## Highlights

- **Check setup before account setup.** Admin's **Check setup** connects to each host with the setup login, after verifying its trusted host key, and reports problems before anything changes: SSH login restrictions such as a disabled root password login, a platform that does not match the host, missing service account requirements, and the sudo setup. It installs nothing, creates no account and records nothing. Account setup repeats the same checks and refuses before touching the host when one fails. The setup guides list each refusal and how to fix it. Refs #1807.
- **Older sudo on Linux and QuantaStor.** sudo older than 1.9.10, as on Ubuntu 22.04, rejected the pattern rules that setup installed. Setup now checks the sudo version on the host. With sudo 1.9.10 or newer it keeps the existing rules. With an older or unrecognized version it installs one exact rule per command for the devices it finds, with no wildcards or patterns in the arguments, and still validates the result with `visudo`. In this mode, if identify lights were requested but setup finds no enclosure slots, it installs read-only rules and says why identify is unavailable. Refs #1820.

## Before upgrading from v0.24.3

1. Record the current image digest and take a verified encrypted FULL backup before updating. Keep your existing Compose files, overlays, and writer fence.
2. If a reverse proxy, identity provider or network policy in front of Admin allows only listed routes, also allow `POST /api/admin/system-setup/preflight`. **Check setup** uses it before account setup. Refs #1807.
3. On Linux and QuantaStor hosts with sudo older than 1.9.10, or with a version setup cannot recognize, setup installs exact per-device rules for the disks present at setup time. Run setup again after adding or replacing disks on those hosts. **Check setup** shows the host's sudo version and which rule mode it will use. Refs #1820.
4. After moving a host from a hand-made sudo setup to Admin's account setup, run `sudo -l -U <service user>` on the host and remove leftover hand-made files in `/etc/sudoers.d`. Setup writes and checks only its own file and does not remove other files that grant the same user, so an older, broader grant can stay active next to the new rules. Refs #1807, #1820.

Existing hosts keep their current sudo rules until setup runs again.

For upgrades from older releases, read the [v0.24.3 notes](RELEASE_NOTES_0.24.3.md), [v0.24.2 notes](archive/RELEASE_NOTES_0.24.2.md), [v0.24.0 notes](RELEASE_NOTES_0.24.0.md), and [Upgrading](https://github.com/gcs8/truenas-jbod-ui/wiki/Upgrading). See the [changelog](../CHANGELOG.md) for the full change list.
