# Release Notes - v0.24.6

This stable patch changes how QuantaStor reads SMART through multipath devices. Admin can now check service health without Docker, use SSH keys supplied by your platform and help you trace leftover sudo grants.

## Highlights

- QuantaStor checks the multipath identity before reading SMART from a physical disk, and a placeholder WWN no longer hides counters when a usable SCSI ID is available. Refs #1860.
- Admin's **Check setup** suggests which files may grant unsafe sudo commands, and opt-in cleanup now handles options such as `--set=ident`. Refs #1860.
- On Kubernetes and installations without a working Docker socket, **Containers** checks services directly and shows **Unknown** when it cannot verify health. Refs #1858.
- Admin can list platform-provided SSH keys without mounting private keys in Admin, and the main UI accepts read-only host keys with strict checking. Refs #1859, #1873.

## Upgrading from v0.24.5

### Before updating

Record the current image digest and take a verified encrypted FULL backup. Keep your Compose files, overlays and writer fence.

### QuantaStor and sudo rules

After upgrading to v0.24.6, rerun **Set up the user** on each QuantaStor node. Run **Check setup** first and review the permissions. Updating the image does not change the rules already installed on the host. Check SMART counters after setup. Refs #1860.

- A restricted SSH gateway must allow the unprivileged, read-only sysfs lookup. For an encrypted disk the reader requires a single underlying multipath map. It selects the first running physical `sd` path in name order and checks the map WWID against the disk's SCSI ID or logical unit ID. A matching mapper number on a partner node is not proof of identity.
- On Linux and QuantaStor, exact sudo rules cover only installed `smartctl` binaries. Repeat setup after upgrading sudo, adding or replacing disks, or changing physical paths or `smartctl` locations. Mapper numbers and aliases need no grants. Renumbering a map alone does not require setup.
- **Remove other sudo grants for this user** remains optional. It can now archive eligible single-user files containing options such as `--set=ident`. Check the backup location and review any files left in place. Suggested sources for unsafe commands are possible matches, not proof: `sudo -l` does not report filenames.

QuantaStor bays with conflicting WWN and SCSI IDs now show the SCSI ID as the LUN. Bays that previously showed a placeholder WWN as the Persistent ID change that ID and log one identity change on upgrade. On every platform, a placeholder slot LUN no longer blocks an otherwise valid SMART reading. When both IDs identify the same disk, the displayed WWN and saved history stay unchanged. Refs #1860, #1875.

### Service health and Docker controls

On Kubernetes, set `ADMIN_AUTO_STOP_SECONDS=0` to avoid restart loops. Admin checks services in the same pod by default, even with a Docker socket mounted. For separate pods, override the relevant [health URLs](https://github.com/gcs8/truenas-jbod-ui/wiki/Admin-UI-and-System-Setup#runtime-control). Manage services through your deployment unless you deliberately select `ADMIN_RUNTIME=docker` with a working socket. Refs #1858.

Without Docker controls, **Containers** shows versions and response times when available. **Unknown** means Admin could not verify health, not that a service stopped. On Docker, check the configured container names if maintenance that pauses services refuses to run. At least one name must match.

### SSH keys and host verification

- **Platform keys are optional.** Set `KEY_LIBRARY_EXTERNAL_DIR` and `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` on Admin, then restart it. Mount regular public key files in the first directory in Admin and matching private keys in the second directory only in the UI. Keep both separate from managed keys. Leave both variables unset for managed keys only. See the [key setup example](https://github.com/gcs8/truenas-jbod-ui/wiki/Admin-UI-and-System-Setup#kubernetes-and-secret-stores). Refs #1859.
- Choose **Use an existing key**, verify its fingerprint against your secret store and use a separate login for setup. **Set up the user** installs the public key. Save the UI's private key path, not Admin's public path. For Git-managed configuration, set `ssh.key_path` in Git. If a platform key disappears on refresh, check the retained path before saving. Unrelated edits preserve the default key path.
- **Read-only host keys.** Create `known_hosts` and verify the pins before mounting it read-only in the UI. Every enabled SSH system sharing the file must check host keys strictly. Automatic pinning still requires UI write access or `/healthz` reports `degraded`. To save a verified key with **Trust this host key**, give Admin write access to the folder. Refs #1873.

For earlier upgrades, see the [v0.24.5 notes](RELEASE_NOTES_0.24.5.md) and [Upgrading](https://github.com/gcs8/truenas-jbod-ui/wiki/Upgrading). See the [changelog](../CHANGELOG.md) for the full change list.
