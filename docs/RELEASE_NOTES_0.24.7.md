# Release Notes - v0.24.7

**Before upgrading, remove `ADMIN_CLEAN_BACKUP_TARGETS_JSON=[]` if you set it.** Admin now refuses to start with an empty list. Leave the variable unset to pause both UI and History during maintenance, or specify a nonempty list containing only `ui` or `history`, for example `ADMIN_CLEAN_BACKUP_TARGETS_JSON=["history"]`. On v0.24.6 an empty list could stop Admin itself. Refs #1900.

## Upgrading from v0.24.6

Record the current image digest, verify an encrypted FULL backup and keep the previous configuration, overlays and writer fence. Preserve custom SSH host pins separately if your old backup did not include them. Keep that backup for rollback: v0.24.6 expects a single file in the Known Hosts group and cannot restore a group with multiple files. Refs #1897.

### SSH host pins and restores

Selecting **Known Hosts** for a backup or debug export now includes the default `data/known_hosts` and eligible `ssh.known_hosts_path` files under the config and data directories. Check the manifest for skipped paths, including files outside these directories and unsafe links. Keep a separate backup of external pins. Refs #1897.

Before importing a backup with custom Known Hosts entries, configure each corresponding `ssh.known_hosts_path` on the destination. Match the root (config or data) and the relative path. A path in the archive alone cannot authorize a write. If the local settings lack the destination or the incoming configuration would change it, import refuses the restore before applying files. Check the original layout rather than blindly copying a path from the error.

UI health now checks an existing default pin file as well as its directory. An unreadable file or a non-file at that path reports `down`. A readable but unwritable file reports `degraded` when automatic pinning needs to write it. A readable, read-only file still works when every enabled SSH system using it checks host keys strictly. Refs #1902.

### Platform SSH keys and Admin credentials

- Set `KEY_LIBRARY_EXTERNAL_RUNTIME_DIR` on the UI **and** Admin. Mount the private files only in the UI. Set `KEY_LIBRARY_EXTERNAL_DIR` on Admin for the matching public files. Use separate directories and regular files, not symlinks. See the [mount example](https://github.com/gcs8/truenas-jbod-ui/wiki/Admin-UI-and-System-Setup#kubernetes-and-secret-stores). Refs #1906.
- Set `ssh.key_id` to the platform key name, for example `reader`, not a path. It takes precedence over `ssh.key_path` and `SSH_KEY_PATH`. If the named key is unavailable, correct the name or mount. No other key takes its place.
- A direct path in a configured platform directory maps to its key name in memory. A legacy `/run/ssh/NAME` maps only if the platform supplies that name and no managed entry has it. An inconclusive lookup leaves the legacy path alone. Loading does not rewrite your configuration. Saving a new platform selection stores `key_id`. For a managed key, leave `key_id` unset.
- Admin preselects the matching platform key. If **SSH Key Source** shows **No key selected**, choose **Use an existing key**. Run **Check setup** with a separate setup login and compare the service key's SHA256 fingerprint with your trusted record before **Set up the user**. **Password only (no key)** supplies no service key for setup. Refs #1906, #1900.
- **Not visible to Admin** describes what Admin can see. The main UI may still receive credentials from the platform. For QuantaStor HA node discovery, enter the API password if Admin has none saved. Admin now prompts before sending a discovery request without it. Refs #1894.

### Scheduled backups and segmented history

In **Backups**, compare the scheduler's last report with Admin's editable settings. Saving updates Admin's `config.yaml`, not the scheduler's environment overrides. Restart the scheduler through your deployment, then choose **Reload list**. Verify the FULL schedule, active targets and whether a passphrase file is configured. That setting does not prove a backup succeeded. Refs #1895.

For segmented history, set `SCHEDULED_BACKUP_STATUS_FILE` on both services. Share the status directory writable by the scheduler and read-only by History. Schedule FULL backups including `history_db`. If cleanup is waiting, check the dashboard, file access and `HISTORY_SEGMENTED_BACKUP_MAX_AGE_SECONDS`. Refs #1901.

The first slow collection that skips a due cleanup for lack of a usable FULL backup starts a timer in the current process. After two `HISTORY_RETENTION_INTERVAL_SECONDS` intervals, History reports `degraded` in `/healthz` (HTTP 200) if it is still waiting. Expiry never permits pruning without a recent, unconsumed FULL backup.

## Other changes

- The image build explicitly requests Debian's `login.defs` and `passwd` updates. The production container smoke test requires both at `1:4.17.5-0+deb13u1` or newer for CVE-2026-150246. Refs #1883, #1884.
- Admin returns 502 for backup downloads when the scheduler sends an unparseable `Content-Length`. Slot history returns 404 for a missing saved view or slot. Refs #1891, #1893.
- On NVMe heat-map tiles, only the line showing the serial number and pool has better contrast. The slot label and device name remain dim. Long Storage Fabric diagnostic events now wrap inside their cards. Refs #1903, #1904, [#1922](https://github.com/gcs8/truenas-jbod-ui/issues/1922).
- The Python base image and runtime dependencies were refreshed, including boto3, FastAPI, Uvicorn, PyYAML and the Prometheus client. Refs #1887, #1888.

For earlier upgrades, see the [v0.24.6 notes](archive/RELEASE_NOTES_0.24.6.md) and [Upgrading](https://github.com/gcs8/truenas-jbod-ui/wiki/Upgrading). See the [changelog](../CHANGELOG.md) for the full change list.
