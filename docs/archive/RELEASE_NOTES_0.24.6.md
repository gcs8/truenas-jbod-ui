# Release Notes - v0.24.6

This stable patch changes how QuantaStor reads SMART through multipath devices. Admin can now check service health without Docker, use SSH keys supplied by your platform and help you trace leftover sudo grants.

## Highlights

- QuantaStor checks the multipath identity before reading SMART from a physical disk, and a placeholder WWN no longer hides counters when a usable SCSI ID is available. Refs #1860.
- Admin's **Check setup** suggests which files may grant unsafe sudo commands, and opt-in cleanup now handles options such as `--set=ident`. Refs #1860.
- On Kubernetes and installations without a working Docker socket, **Containers** checks services directly and shows **Unknown** when it cannot verify health. Refs #1858.
- Admin lists platform SSH keys without access to their private keys, and the main UI no longer reports degraded health for a readable, read-only `known_hosts` file when every enabled SSH system using it checks host keys strictly. Refs #1859, #1873.

## Upgrading from v0.24.5

### Before updating

Record the current image digest and take a verified encrypted FULL backup. Keep your Compose files, overlays and writer fence.

### QuantaStor and sudo rules

After upgrading to v0.24.6, run **Check setup**, review the permissions and rerun **Set up the user** on each QuantaStor node. Updating the image does not change the rules already installed on the host. Confirm that each node shows SMART counters for encrypted bays. We verified the encrypted multipath SMART path with synthetic sysfs fixtures and list-only sudo tests. We have not yet tested it on QuantaStor hardware. Refs #1860.

- If you restrict SSH commands, allow the read-only sysfs lookup without sudo. See `SmartMapLookup` in `app/services/quantastor_smart.py` for the command. Only the trailing mapper paths change from disk to disk. For an encrypted disk the reader requires a single underlying multipath map. It selects the first running physical `sd` path in name order and checks the map WWID against the disk's SCSI ID or logical unit ID. A matching mapper number on a partner node is not proof of identity.
- **Linux and QuantaStor:** With sudo older than 1.9.10 or an unrecognized version, setup installs exact per-device rules. **Check setup** shows the mode. Exact mode grants SMART access only for installed `smartctl` binaries. The 4,096-rule limit still applies. Rerun setup on each affected node after adding or replacing disks, changing physical paths or `smartctl` locations, or upgrading sudo. Mapper renumbering alone needs no new grants. Regex grants for sudo 1.9.10 and newer are unchanged.
- **Remove other sudo grants for this user** remains optional. It can now archive eligible single-user files containing options such as `--set=ident`. Check the backup location and review any files left in place. Suggested sources for unsafe commands are possible matches, not proof: `sudo -l` does not report filenames.

QuantaStor bays with conflicting WWN and SCSI IDs now show the SCSI ID as the LUN. Bays that previously showed a placeholder WWN as the Persistent ID change that ID and log one identity change on upgrade. On every platform, a placeholder slot LUN no longer blocks an otherwise valid SMART reading. When both IDs identify the same disk, the displayed WWN and saved history stay unchanged. Refs #1860.

**SATA/ATA disks on every platform:** If `smartctl` JSON omits `logical_unit_id`, the app now derives a LUN from a valid NAA-5 `wwn` object and compares it with the bay's expected LUN. It rejects mismatched SMART readings and marks the ID unread for malformed or non-NAA-5 `wwn` objects. If SMART data disappears after upgrading, compare the disk's WWN with the bay's LUN and report any mismatch. Refs #1860.

### Service health and Docker controls

**Kubernetes:** A mounted Docker socket no longer enables controls unless you set `ADMIN_RUNTIME=docker`. Set `ADMIN_AUTO_STOP_SECONDS=0` to avoid restart loops. Admin checks services in the same pod by default. For separate pods, override the `ADMIN_CONTAINER_*_LIVEZ_URL` settings for the relevant [health URLs](https://github.com/gcs8/truenas-jbod-ui/wiki/Admin-UI-and-System-Setup#runtime-control). Refs #1858.

**Docker:** Maintenance that pauses services now refuses to run unless at least one of `ADMIN_CONTAINER_UI_NAME`, `ADMIN_CONTAINER_HISTORY_NAME` or `ADMIN_CONTAINER_ADMIN_NAME` matches a container in Docker's inventory. Stopped containers count as matches. Only running targets are paused. A UI or History name that doesn't match is treated as not running, so that service keeps running during maintenance. Check these names if you renamed containers. Refs #1858.

Without Docker controls, **Containers** shows versions and response times when available. **Unknown** means Admin could not verify health, not that a service stopped.

**Maintenance targets:** Don't set `ADMIN_CLEAN_BACKUP_TARGETS_JSON` to an empty list (`[]`). Admin treats an empty list as every managed container, including Admin itself, so a backup or restore that stops services could stop Admin during the operation. This behavior predates v0.24.6 and is tracked in #1878. Leave the setting unset for the default `["ui","history"]`, or list the services to pause.

### SSH keys and host verification

- For platform SSH keys, set `KEY_LIBRARY_EXTERNAL_DIR` (public keys in Admin) and `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` (private keys only in the UI) on Admin and restart it. Keep the directories separate from each other and from managed keys. Use regular public key files. Admin skips symlinks, including those in projected Kubernetes Secret volumes. Leave both settings unset for managed keys only. See the [key setup example](https://github.com/gcs8/truenas-jbod-ui/wiki/Admin-UI-and-System-Setup#kubernetes-and-secret-stores). Refs #1859.
- With the platform key picker enabled, Admin refuses typed platform paths for account setup. Choose **Use an existing key** instead. For SSH from Admin itself, including QuantaStor HA node discovery and ESXi host preparation, use **Password only (no key)**. Switch back to the platform key before saving. Refs #1859.
- Verify the selected key's fingerprint against your secret store and use a separate login for setup. **Set up the user** installs the public key. Save the UI's private key path, not Admin's public path. For Git-managed configuration, set `ssh.key_path` in Git. If a platform key disappears on refresh, check the retained path before saving. Unrelated edits preserve the default key path.
- The UI no longer reports `degraded` for a readable, read-only `known_hosts` file when every enabled SSH system sharing it uses strict checking. Create the file and verify the pins before mounting it read-only. Automatic pinning needs UI write access. **Trust this host key** needs Admin write access to the folder. Refs #1873.
- If the configured `known_hosts` path points to a directory, a dangling symlink or another non-regular file, UI `/healthz` now reports `down` (HTTP 503) with or without strict checking. Check the bind mount and point `ssh.known_hosts_path` or `SSH_KNOWN_HOSTS_PATH` at a regular file. Refs #1873.

For earlier upgrades, see the [v0.24.5 notes](../RELEASE_NOTES_0.24.5.md) and [Upgrading](https://github.com/gcs8/truenas-jbod-ui/wiki/Upgrading). See the [changelog](../../CHANGELOG.md) for the full change list.
