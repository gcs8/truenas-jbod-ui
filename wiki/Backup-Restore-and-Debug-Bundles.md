# Backup, restore, and debug bundles

Open Admin on port `8082` to create backups, restore application state, or collect support files.

## Choose the right tool

| Tool | Output | Importable? | Use it for |
| --- | --- | --- | --- |
| `Full Backup` | restore-grade archive | yes | Migration and disaster recovery |
| `Debug Bundle` | support archive | no | Sharing selected, scrubbed diagnostic files |
| `Export Snapshot` | self-contained HTML file | no | Sharing one enclosure or storage view offline |
| `Preview Orphan Purge` | maintenance action | not an export | Removing history for deleted systems |
| `Move history` | maintenance action | not an export | Moving orphaned history to a current saved system ID |

Use `Full Backup` if you may need to restore the data. Use `Debug Bundle` only for inspection. Use `Export Snapshot` when the recipient needs an offline bay map rather than application state.

## Create a full backup

Full Backup exports are encrypted by default. Select the state groups needed for the restore:

- `config/config.yaml`
- `config/profiles.yaml`
- slot mappings and slot-detail cache JSON
- the history SQLite database

Admin also selects these groups by default. Clear all three to turn off encryption.
Plain exports, Settings backups and debug bundles never include them, even with scrubbing off:

- `config/ssh` (SSH keys, and the Proxmox token secrets that Admin saves; the
  old one stays as an unused `proxmox-v1-` file that `config.yaml` doesn't name, and
  in full backups with secrets: if it must stop working, revoke the token in
  Proxmox, then delete the file by hand)
- imported TLS trust bundles
- shared `known_hosts` and configured pin files under the config or data folder

Keep the passphrase off the server. Anyone with it and an encrypted copy can
read the private keys. Save `.env` and external secrets separately.

Selecting a locked path forces encrypted output: `.tar.zst.enc` when the backup includes the history database and the file format is `tar.zst` (the default), otherwise `.7z`. The Admin service rejects an unencrypted export of unsanitized state unless `ADMIN_ALLOW_PLAINTEXT_BACKUP_EXPORT=true` is set. That override creates a sensitive plaintext archive. It does not make the archive safe to share.

The admin service sends the 7z passphrase through a private, bounded terminal prompt. It does not place the passphrase in process arguments or command output. The passphrase may contain spaces, including trailing spaces, but it cannot contain carriage returns or line feeds.

## Restore a backup

For a migration:

1. Export a full backup from the source deployment.
2. Start the target Docker deployment with separate local directories.
3. Choose the bundle in Admin on the target deployment.
   Supply the original passphrase if the archive is encrypted.
4. Select `Restore from backup`. The Admin service inspects the exact bytes and shows
   the observed encryption mode, selected groups, and aggregate counts.
5. Confirm that inspection. Import then requires the short-lived, single-use
   receipt and rehashes the same bytes before any service stop or restore parse.
6. Restart the main UI and any enabled sidecars.
7. Check `/livez`, the runtime selector, one live enclosure, and one history drawer or dashboard view.

Run the first restore in a disposable stack with separate ports and state directories. Do not test import, restore, purge, adopt, delete, or runtime overrides against a long-running deployment unless you intend to change it.

### Pause writers before restoring

Admin has Docker control only when it can read the containers. With Docker
control, both `Restore from backup` and `Restore` in the backup library verify
that writers are stopped. By default Admin stops both the main UI and History
in any state other than `created`, `exited`, `dead` or `removing` (including a
container in a restart loop) and starts only the ones that were active before
afterwards. Leave both options checked for normal restores.

If Docker lists no main UI or History container under the name Admin expects,
Admin checks whether something still answers at that service's health URL. If so,
the restore is refused and names the setting to correct
(`ADMIN_CONTAINER_UI_NAME` or `ADMIN_CONTAINER_HISTORY_NAME`); you can also stop
that container yourself. If nothing answers, a service that isn't installed
doesn't block the restore. If Admin finds neither of them, it asks for the same
extra confirmation as without Docker control.

If you clear the pause option, stop the writers yourself first. Admin checks
Docker again before replacing data, even with `stop_services=false`, and an
extra confirmation never replaces stopping a running service that Docker
reports. Check the container names, including History if deployed. Don't run
other writers or start containers from outside Admin during a restore. If a
stop or check fails, verify which services are running and try again. A refusal
before data is replaced does not use up the inspection receipt. In Admin, press
**Check backup** or **Restore from backup** again.

**Without Docker control (Kubernetes, no socket, denied or unresponsive socket,
a folder at that path, or none of the configured containers known):** Both
`Restore from backup` and `Restore` in the backup library stay available in
Admin. The archive check before anything is changed and rollback after a
failure work the same as with Docker. Because Admin cannot pause or verify the
main UI and History there, health checks never prove they stopped, and the
pause/restart checkboxes are hidden. Admin asks for one extra confirmation that
names the risk (with Cancel focused), and the server requires that confirmation
(`stop_services=false&confirm_unpaused=true`). Do not give Admin cluster
permissions or point it at an unrelated Docker socket. Issue #2054 will let
Admin pause its own parts before a restore. On Kubernetes you can also restore
while the app is stopped, see [Backups on Kubernetes](#backups-on-kubernetes).

**If History is busy,** the restore stops and Admin says what happened:

- `History was busy, nothing was changed. Try again.` Settings that were already
  replaced are back, History was not touched, and saved readings are still there.
- `History was busy and the restore was undone.` The earlier settings and History
  are back.
- `History was busy and the restore could not be fully undone.` Settings and
  history may not match. The earlier History is in the history folder as
  `history.db.before-restore-<id>`. The message names the folder in the Admin
  container that keeps the other earlier files; the Backups page hides the path,
  so look in the Admin log there. Copy the folder before you recreate the container. If a
  restore fails for another reason and can't be undone, the Admin log names the
  folder too. From then on it counts as an interrupted restore, see below.

**If a restored file changes while it is being put in place** (segmented
History), the restore stops and the earlier settings and history are back. What
did not match is kept next to them as `.<name>.mismatch-<id>`. The Backups page
hides the path; the Admin log shows it. This can be a sign of a bad disk or of
another program writing there. The app never deletes that copy and it can be as
large as your history, so delete it yourself when you no longer need it.

Check the backup again before you retry. After a refused restore the page reads
the container state again and offers what works now.

**With segmented History, keep every backup folder apart from the segments folder.** A
restore replaces the whole segments folder. Admin refuses a backup with History, when
you check it and when you restore it, if `HISTORY_BACKUP_DIR`,
`HISTORY_LONG_TERM_BACKUP_DIR` or `SCHEDULED_BACKUP_DIR` lies in that folder or the
other way round. It names both folders and the setting to change. It can't notice one
folder that is mounted under two paths.

**The earlier History is always kept,** whatever state it is in. After a restore it lies
in the history folder as `history.db.before-restore-<id>`, and Admin names it. If it had
log files (`-wal`, `-shm` or `-journal`), they lie beside it under the same name. Keep them
together: the log can hold the last readings. With segmented History there is also
`segments.before-restore-<id>`, and a database that SQLite can't read is called
`history.db.damaged-before-restore-<time>` instead. The files are renamed, so the
restore needs no extra space for them. But they take as much space as your History did
before, again for each restore, and nothing deletes them. They are in no later backup.
Delete them when you have checked that the restored History is right.

Stop every other program that has `history.db` open, for example a database viewer.
If Admin sees one, it refuses the restore before it changes anything. It can't see every
one, for example on a share without file locks.

**If a restore is interrupted** (a power cut, or Admin is killed), settings and
history can be a mix of old and new. Admin, the main page and History then say
so, name the earlier files that were kept, and say what to do. History stays
closed, so nothing is added to the mix. It ends when you follow the advice:

- Usually: restore the same backup again in Admin. Another backup works too if
  it contains at least the same parts. Admin then removes the kept files, except the
  earlier History (`*.before-restore-<id>`).
- With segmented History, if the restore had already begun to replace files:
  press **Finish or undo** in the notice at the top of the Admin page. Admin
  compares all files with what the restore recorded, says how far it got, and
  offers what is possible:
  - **Undo the restore** puts the earlier files back and removes the restored
    ones. The backup itself is not touched. This is the only way if the restore
    stopped before it was complete. If you want the backup, undo first, then
    restore the same backup again.
  - **Finish the restore** keeps the restored files and deletes the earlier ones.
    The earlier History is kept under another name, see above.
    It is offered when all files of the backup are in place. Undo is offered too
    then, as long as the complete earlier History is still there and can be read.

  Admin pauses the main UI and History for this, if they are running, and starts
  again what it paused. What was already stopped, for example by the interrupted
  restore, stays stopped: Admin names it, and you start it under **Containers**.
  Where Admin can't pause them, stop both yourself first and start them afterwards;
  Admin can't tell there whether they are running. If Admin is stopped again in the middle,
  press the button again and make the same choice. If the notice then asks for
  the same backup again, restore it. The second way is the command in the notice,
  run on the server. It finishes a complete restore and undoes any other.

A History that is already open answers nothing until then, and opens again by
itself. One that was started meanwhile says when it needs a restart.

**One restore at a time.** If two Admin containers share the same folders, the
second one refuses and asks you to wait. This needs file locks. On a share
without them the second restore is not refused, and a running restore is
reported as interrupted until it ends.

**Keys and trust:** Restore uses the destination folder's owner and mode `0600`
for files, or `0640` for app-owned keys, trust and pins when the separate backup
user needs to read them through `APP_GID`. Populated SSH and TLS folders and
existing host pins stay in place, even on separate mounts. Restore skips and
reports read-only targets. A `0400` or `0444` settings file in a writable folder
can still be replaced and keeps its mode. Supply missing credentials for the
systems listed. For custom pins, set the matching `ssh.known_hosts_path` locally
before restoring. An archive cannot choose an arbitrary destination.

**A target that needs replacing but is mounted on its own,** such as only `config.yaml`,
`config/ssh`, `config/tls`, `history.db` or `history/segments`, can't be
replaced. Restore refuses it before pausing services, changing files or writing
the interrupted-restore note, names the path, and leaves the inspection receipt
valid. Mount its folder instead, or restore a backup without that part.

The note is a file named `.truenas-jbod-ui-restore-interrupted`, next to
`config.yaml` and next to the History database. Delete both only if you have put
the files right yourself, or finished the restore with an app version up to
0.24.8, which doesn't know the note.

Admin and the backup services also remove, when they start, the unencrypted work
folders that a killed backup or restore left in their temporary folder. Folders
in use, and the one an interrupted restore still needs, stay. A folder left by
version 0.24.8 or older goes once it is a day old.

### Which backups this deployment accepts

A backup carries the app version that wrote it. Restore compares that version
with the running one **before it extracts or replaces anything**:

- **Newer than this deployment**: refused, with
  `This backup was made by v0.24.0; this deployment is v0.23.0. Upgrade before
  restoring.` Upgrade the target first, then restore. Nothing on disk is
  touched by the refused attempt.
- **Same version**: accepted.
- **Older**: accepted. Inspection shows a note that settings and history are
  brought up to date during restore.
- **No readable version in the manifest**: accepted, and the schema-version
  check still applies.

A backup whose *schema* is newer is refused the same way:
`This backup was made by a newer version of the app (schema version 3). Upgrade
first, then restore.`

A hot-only deployment exports backup schema 1. A deployment with `HISTORY_SEGMENT_CATALOG_PATH` exports schema 2. Schema 2 includes the hot database, every immutable segment, and the complete catalog generation. Restore validates every member and stages the hot database and segment directory as one rollback-capable transaction. The target must configure `HISTORY_SEGMENT_CATALOG_PATH` before restoring schema 2.

The segment writer seals files up to 1.5 GiB each; file-backed FULL restore does not impose that ceiling on an existing segment. Allow temporary-disk and archive space for the hot database plus every active segment.
Free-space checks are best-effort: another process can use the same disk space after a check succeeds.

The base Compose file keeps large temporary workspaces on disk-backed scratch
inside an existing state mount. `TMPDIR` points history work at `/app/history`,
admin work at its dedicated `/app/host-prep` volume, and the one-shot backup
worker at `/app/backups`. SQLite's own sort and VACUUM files in the history
service go to `/app/history/.sqlite-tmp` whatever `TMPDIR` says, unless
`SQLITE_TMPDIR` is set; backups never include that folder. The private `/tmp` tmpfs remains available for small
library/runtime files, but full backup and restore archives do not consume that
memory-backed filesystem.

The restore contract is measured for a **1 GiB admin container**. Archive and
AES-GCM processing use **1 MiB** chunks. The 2 GiB non-history expanded archive limit
is identical during export construction, export verification, and import. Large ZIP,
TAR, and decrypted members remain file-backed. Do not raise these limits to
compensate for memory regressions.

## Optional scheduled state backups

For automatic config backups after changes, cron full backups, remote copies and retention, see [Automatic backup archive and remote targets](#automatic-backup-archive-and-remote-targets). The one-shot runner below is unchanged.

Scheduled backups run in a separate one-shot container with no published port, network, or Docker socket. Start that container from a host timer.

The root-compatible base runs backup as `0:0`, matching history ownership for both
new files and root-owned predecessor state. It still drops all capabilities,
uses a read-only container filesystem, and enables no-new-privileges. Access uses
ordinary owner/group permissions, not a root permission bypass. No upgrade step
changes history ownership or makes data world-readable.

The optional `docker-compose.nonroot.yml` overlay and development Compose retain
the separate backup default `1000:1000`. Explicit `BACKUP_UID` and `BACKUP_GID`
always win. Keep an existing prepared non-root deployment's full Compose chain
and explicit IDs on image-only updates. Do not switch its producer to the root
base while retaining a separate backup UID: newly created `root:root 0660` history
is not readable by that UID. Conversely, do not switch an existing backup UID to
root without preparing its private output, passphrase, and status ownership.

If adopting the root-compatible base, use the root backup setup below. If retaining
a separate backup UID, use the prepared non-root overlay and the explicit setup
below. A separate UID cannot access a `root:root 0700` history directory just by
adding a group. Changing only the producer's group also leaves old root-owned
files inaccessible. Neither is an automatic upgrade repair.

A scheduled backup that includes `history_db` uses the encrypted `.tar.zst.enc` stream format by default, including segmented history, or encrypted `.7z` when `BACKUP_FULL_ARCHIVE_FORMAT=7z` (see "Full backup archive format"). A backup without `history_db` uses the native encrypted `.tar.zst.enc` envelope. The restore path accepts every format, including `.7z` backups made by earlier versions.

### Create the passphrase and state directories

Create a private passphrase file under `config/backup-secrets`. Do not put the passphrase in `.env`, a command argument, or a unit file.

```bash
BACKUP_UID=0
BACKUP_GID=0
APP_GID=10001
sudo install -d -o "$BACKUP_UID" -g "$BACKUP_GID" -m 0700 \
  config/backup-secrets backups backups/scheduled
sudo install -d -o "$BACKUP_UID" -g "$APP_GID" -m 2750 backup-status
sudo install -o "$BACKUP_UID" -g "$BACKUP_GID" -m 0600 /dev/null \
  config/backup-secrets/scheduled-backup-passphrase
read -rsp 'Scheduled backup passphrase: ' BACKUP_PASSPHRASE
printf '%s' "$BACKUP_PASSPHRASE" | sudo tee config/backup-secrets/scheduled-backup-passphrase >/dev/null
unset BACKUP_PASSPHRASE
```

The Compose files mount `config/backup-secrets` read-only at `/run/backup-secrets`.

These commands initialize a new backup setup, not an existing passphrase or
archive directory. Preserve existing files on upgrade. For the prepared non-root
overlay or development Compose, substitute `BACKUP_UID=$(id -u)` and
`BACKUP_GID=$(id -g)` before running the initialization commands, then put those
same numeric values in `.env`. Set `APP_GID` to the prepared application group.

### Configure the one-shot runner

Add the complete runner configuration to the ignored local `.env`:

```dotenv
BACKUP_UID=0
BACKUP_GID=0
SCHEDULED_BACKUP_ENABLED=true
SCHEDULED_BACKUP_DIR=/app/backups/scheduled
SCHEDULED_BACKUP_STATUS_FILE=/app/backup-status/scheduled-backup.json
SCHEDULED_BACKUP_RETENTION_COUNT=14
SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON=["config_file","runtime_overrides_file","profile_file","mapping_file","sas_fabric_alias_file","slot_detail_file","history_db"]
SCHEDULED_BACKUP_PASSPHRASE_FILE=/run/backup-secrets/scheduled-backup-passphrase
HISTORY_SEGMENTED_BACKUP_MAX_AGE_SECONDS=129600
```

For the root base, keep `0:0`. For a prepared non-root deployment, replace these
IDs with the values used to initialize the backup directories and passphrase.
Blank IDs use each Compose chain's defaults; copying `.env.example` does not
force a separate UID on the root base. `APP_GID` remains a positive shared-status
group, default `10001`, even when history and backup run as root. Do not set it
to `0` to match root history ownership; the status validator rejects that value.

The backup container keeps its selected UID and GID and receives `APP_GID` as a supplemental group. The setgid `2750` status directory makes atomic status-file replacements inherit that group. The directory must be owned by the selected backup UID and `APP_GID`; validation is unchanged for root. Status files use `0640`. Archives and the passphrase remain private `0600` files.

The segment directory uses exact mode `0750`; segments and `catalog.json` use exact mode `0640`. Their owner and group match the hot history database.

The history database owner owns segment publication. With the root base, history
and backup share that owner. With the prepared non-root overlay, the separate
backup UID reads published segments through `APP_GID` and cannot modify them.
In that overlay, history directories need group traversal, the hot database
needs group read/write, and its parent needs group write for SQLite sidecars.

Do not run migration, sealing, rotation, or recovery as host root when the hot database belongs to the non-root application UID. The publisher rejects a process whose effective UID does not own the hot database. This prevents a root-owned replacement from making the history service read-only.

### Repair old segmented-history permissions

A deployment with a `0600` catalog or segments needs one bounded permission repair
before adopting a separate backup UID. This is explicit non-root setup, not a
requirement for root-owned state with the root-compatible base and root backup.

1. Run `COMPOSE_PROFILES='*' docker compose down`.
2. Verify that the history root, `history.db`, `segments/catalog.json`, and cataloged `segment-*.sqlite3` paths point to the intended directories and regular files.
3. Set the history root owner to `APP_UID:APP_GID` and mode `0770`.
4. Set the writable `history.db` owner and group to the same identity and mode `0660`.
5. Set the segment directory to mode `0750`.
6. Set only the active catalog and cataloged segment files to mode `0640`.
7. Restart the history service.
8. Run a manual full backup and verify its status before allowing retention or rotation.

Do not recursively relax rollback snapshots, pending journals, or unrelated history files.

### Run and verify one backup

Run a backup manually before enabling a timer. Naming the worker selects it for
this run; you do not need to list `backup` in `COMPOSE_PROFILES` for a timer:

```bash
docker compose run --rm enclosure-backup
```

The runner writes private `0600` archives, validates the archive through restore preflight, avoids overwriting an existing name, writes `0640` status, and then removes old archives as described in [Which old archives the one-shot runner removes](#which-old-archives-the-one-shot-runner-removes).

When `history_db` is selected, the runner creates `.tar.zst.enc` (or `.7z` with `BACKUP_FULL_ARCHIVE_FORMAT=7z`). Without `history_db`, it creates a validated inner system backup and encrypts the `.tar.zst.enc` envelope with AES-256-GCM, a per-file salt, and a per-file nonce. Import either format through the admin restore path with the same passphrase.

### Which old archives the one-shot runner removes

The newest `SCHEDULED_BACKUP_RETENTION_COUNT` archives always stay. An older one
is removed only when that many newer archives contain everything it contains, and
one of those has just been read back. This is the same rule the backup scheduler
uses. A run of backups without History therefore never pushes out the last ones
that have it.

- **What an archive contains** is checked when it is made and remembered in a
  small file beside the status file, for example `scheduled-backup-files.json`.
- **Archives that are already there** are read once with the current passphrase,
  up to three per run, newest first. With 30 old archives this takes about ten
  runs, and up to eight more archives than the limit can be there meanwhile. One
  read takes about as long, and as much temporary space, as checking the new
  backup. If there is no room, the runner says so and tries again next time.
- **An archive that cannot be read stays,** and does not count as a replacement
  or towards the limit. That is so for a `.7z` file the runner did not remember,
  a hard-linked file, another passphrase, or damage. It may still hold the only
  copy of something, so check it in Admin with the passphrase it was made with.
- **An archive dated later than the backup just made stays too,** and does not
  count either. So the new backup always stays, also after the clock was wrong.
- **A History without a single reading or event does not count as History.** An
  installation that never used History rotates as usual, and an empty database
  that replaced a lost one does not push out the good backups.
- **A new History that replaced a lost one does not count either,** also once it
  has readings, until you
  [[start over|History-Maintenance-and-Recovery#the-earlier-history-is-gone]].
- Links and files with other names are never touched.

If other archives stay besides the newest readable ones, the log and
`scheduled-backup-files.json` say how many, since when, and for each reason why
and what to do. They also give two lists:

- **Can be deleted** (`can_delete`): if you need the space. A newer archive that
  contains everything in them was read back in the same run. The list is true for
  that run, so use the latest one.
- **Keep** (`keep`): the newest readable archive with something in it, or one
  with a date that cannot be right.

The log shows up to five names per list; the file has all of them. If you stopped
using a file or History on purpose, move the listed archives to another folder.
`scheduled-backup.json` keeps its format, so an older app version can still read
it. To have the runner read all archives again, for example after correcting the
passphrase, delete `scheduled-backup-files.json`; `.7z` archives are then unknown.

If the disk is full, the backup fails before anything is removed. Once the new
backup is saved, an error while reading or removing older ones does not make the
run fail. That includes too little room for temporary files. It is in the log and
under `problem` in `scheduled-backup-files.json`.
`/healthz` and the Backups page show it as a warning, and the metric
`truenas_jbod_ui_scheduled_backup_cleanup_error` is `1`, until a clean-up works.

### If History is missing, empty or damaged

A backup or export reads the History database as it is. It never creates,
upgrades, sets aside or replaces it.

- If the database is missing, damaged or an empty file, or segments are left without
  their database or catalog, the backup fails, no older backup is removed, and
  the reason appears under `Backups` in Admin and in the backup's log. Restore a
  backup in Admin. If you have none, restart History in Admin: it keeps a damaged
  file under another name and starts a new database. Segmented History can only
  be restored, also when a single segment is missing or damaged.
- An export from Admin checks the pages of the database, as the scheduled
  backups do, and fails if it is damaged.
- If a file such as `-wal` or `-shm` is next to a segment, or a segment is a link,
  the backup names that and does not ask for a restore: the segment itself can be
  healthy.
- If a rotation or migration of segmented History, or any restore, was interrupted,
  the backup or export fails and says what to do. After a restore, follow the steps
  that Admin shows. Otherwise restart History first. A restore that was interrupted
  before it reached the History folder changed nothing there: a backup still works,
  and it is good if nothing else is missing from it.
- If a newer release wrote the database, this version is too old to back it up.
  Run the newer release again. A restore is not needed.
- If the History folder is empty, the app takes it as never used: the backup
  contains the other selected groups and lists `history_db` as absent. With
  segmented History an empty folder is a failure too, because only used History
  is ever segmented.
- If another program keeps the database locked, the backup fails and the next
  run tries again.

### Enable the systemd timer

The supplied unit files assume the Compose project is in `/opt/truenas-jbod-ui`. If your deployment uses another directory, update `WorkingDirectory`, `ConditionPathExists`, and `ReadWritePaths` together.

After the manual backup and restore test succeed, install and enable the timer:

```bash
sudo install -m 0644 deploy/systemd/truenas-jbod-system-backup.service /etc/systemd/system/
sudo install -m 0644 deploy/systemd/truenas-jbod-system-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now truenas-jbod-system-backup.timer
systemctl list-timers truenas-jbod-system-backup.timer
```

### Understand backup status and retention

The main UI reads a secret-free status file and exports metrics for run count, last success, last failure, age, size, and failure state. Metric labels omit the destination, artifact name, selected groups, error text, and passphrase-file path.

Hot-only history uses a single-SQLite snapshot schedule. Segmented history cannot use that snapshot because it also needs the catalog and immutable segments.

Segmented hot-data retention runs only when the status file records a recent successful encrypted full backup that includes `history_db`. The default maximum age is `129600` seconds, or 36 hours. A valid status also needs a positive run count, archive size, digest, and owned artifact name. Missing, stale, failed, incomplete, or history-excluding status blocks pruning.

Mount the whole history directory writable in the one-shot backup container. Do not file-bind only `history.db`; segmented locking rejects database-file mount points. Size the backup destination and temporary workspace for the hot database and every active segment.

See [Segmented history v2](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/SEGMENTED_HISTORY_V2.md) for migration, recovery, rollback, and catalog procedures.

### Backups on Kubernetes

**Full Backup** and **Restore** in Admin work on Kubernetes too. Admin can't stop
the main UI and History there, and in one shared pod you can't stop them without
Admin. For a restore with everything stopped, run the Job below. It needs no
Docker socket, no cluster permissions and no network.

- **Back up:** use this pod template in a CronJob with
  `command: ["python", "-m", "history_service.scheduled_backup_main"]`. The app
  keeps running. `config` and `data` may be read-only for it.
- **Restore:** the same template with the `restore_backup_main` command shown here.

```yaml
apiVersion: batch/v1
kind: Job
metadata:
  name: jbod-restore
spec:
  backoffLimit: 0
  template:
    spec:
      restartPolicy: Never
      automountServiceAccountToken: false
      securityContext:            # the same IDs as the app's pod
        runAsUser: 10001
        runAsGroup: 10001
        fsGroup: 10001
        fsGroupChangePolicy: OnRootMismatch
      containers:
        - name: restore
          image: IMAGE-OF-THE-APP   # exactly the same tag or digest, see below
          command: ["python", "-m", "history_service.restore_backup_main"]
          args: []                # first empty, then ["NAME"], then ["NAME", "--apply"]
          securityContext:
            readOnlyRootFilesystem: true
            allowPrivilegeEscalation: false
            capabilities: {drop: ["ALL"]}
          env:
            - {name: TMPDIR, value: /app/backups}
            - {name: APP_GID, value: "10001"}          # the fsGroup
            - {name: HISTORY_SQLITE_PATH, value: /app/history/history.db}
            # Only with segmented History:
            # - {name: HISTORY_SEGMENT_CATALOG_PATH, value: /app/history/segments/catalog.json}
            - {name: SCHEDULED_BACKUP_ENABLED, value: "true"}
            - {name: SCHEDULED_BACKUP_DIR, value: /app/backups/scheduled}
            - {name: SCHEDULED_BACKUP_STATUS_FILE, value: /app/backup-status/scheduled-backup.json}
            - {name: SCHEDULED_BACKUP_RETENTION_COUNT, value: "14"}
            - {name: SCHEDULED_BACKUP_PASSPHRASE_FILE, value: /run/backup-secrets/passphrase}
            - name: SCHEDULED_BACKUP_INCLUDED_GROUPS_JSON
              value: '["config_file","runtime_overrides_file","profile_file","mapping_file","sas_fabric_alias_file","slot_detail_file","history_db","ssh_keys","tls_trust","known_hosts"]'
          volumeMounts:           # one volume with folders, or separate volumes
            - {name: state, mountPath: /app/config, subPath: config}
            - {name: state, mountPath: /app/data, subPath: data}
            - {name: state, mountPath: /app/history, subPath: history}
            - {name: state, mountPath: /app/backups, subPath: backups}
            - {name: state, mountPath: /app/backup-status, subPath: backup-status}
            - {name: tmp, mountPath: /tmp}
            - {name: passphrase, mountPath: /run/backup-secrets, readOnly: true}
      volumes:
        - name: state
          persistentVolumeClaim: {claimName: jbod-state}
        - name: tmp
          emptyDir: {}
        - name: passphrase
          secret: {secretName: jbod-backup, defaultMode: 0400}
```

Replace `IMAGE-OF-THE-APP` with the image the app runs, so that both are the same
version. Read it before you stop the app (`statefulset` instead of `deployment` if
you use one):

```bash
kubectl get deployment APP -o jsonpath='{.spec.template.spec.containers[*].image}'
```

If that is a tag that moves, such as `latest`, use the digest the pod really runs:

```bash
kubectl get pod POD -o jsonpath='{.status.containerStatuses[*].imageID}'
```

To restore:

1. Run the Job without arguments. Its log lists the backups in the folder. To
   restore into new, empty volumes, put the backup there first.
2. Run it with the name of a backup. It checks the backup, says what is in it and
   what you have to stop, and changes nothing.
3. Stop everything it names: pause GitOps, suspend the backup CronJob, scale the
   app to `0` and wait until the pods are gone.
4. Run it with the name and `--apply`.
5. Start the app, the CronJob and GitOps again.

The command restores only encrypted backups, as the backup job makes them: anyone who can
write to the backup folder could put an unencrypted one there. If you know where such a
backup comes from, restore it in Admin.

Delete the finished Job before you run the next one (`kubectl delete job jbod-restore`).
Keep this one name: then Kubernetes can't run two restores at once. The command
also refuses a second restore while one runs, but that needs file locks between
the pods. Some network storage has none, for example NFS mounted with `nolock`.

**The state from before is kept.** Before it replaces anything, the command backs
up the current settings and History as `before-restore-<time>` in the backup
folder, with the same passphrase. No clean-up deletes this file, so remove it
yourself when you no longer need it. To go back, restore it the same way. Going back
does not remove address overrides and bay assignments that the restored backup
brought and that did not exist before. Existing keys and certificates are never
replaced, as in Admin.

If the settings can't be backed up, or the command sees that History is still in use,
nothing is restored.
If only History can't be backed up, whatever the reason, the command copies its files
to `history-before-restore-<time>` in the history folder and prints the name. This
needs as much free space as History itself. Without it, nothing is restored.

After an interrupted restore, the next run makes no new copy, because the files can be
a mix. The copies of the first run stay. A restore that Admin started makes none.

Each run also keeps the earlier History under another name, as Admin does, and prints the
names. So the volume needs room for both until you delete what you no longer need.

**Keep the backup folder apart from the History segments.** A restore replaces the
whole segments folder. The command refuses to restore if the two lie in one another.

**If the Job is killed halfway,** run it again with the same arguments. With
segmented History it can answer with a recovery command instead. Run that in
the same pod template with `APP_SERVICE_ROLE=admin`, then restore again. Set
`fsGroupChangePolicy: OnRootMismatch` on every pod that uses the volume. Without
it, Kubernetes changes file permissions at each start, and the recovery can refuse
files that changed. Restore into new volumes then.

**Good to know**

- The restore can't replace a `config.yaml` that comes from a mounted ConfigMap, and it
  can't run while `config.yaml` can't be read as YAML. Put the file on the volume, or
  repair or move it away first.
- All pods that use a `ReadWriteOnce` volume must run on the same node. With
  `ReadWriteOncePod` a CronJob can't run beside the app, so use **Full Backup** in
  Admin.
- Mount `backup-status` read-only in the main UI and History too, and set
  `SCHEDULED_BACKUP_STATUS_FILE` there. Then they show failed backups, and
  segmented History can clean up.
- The long-running backup scheduler does not work on a volume with an `fsGroup` yet.
  Use the CronJob.

## Automatic backup archive and remote targets

The beginner install's `compose.yaml` from v0.24.0 includes the scheduler. For
NFS targets, download the matching `docker-compose.backup-nfs.yml` overlay.
An image-only update cannot add a service to an older Compose file. On a
v0.22.2 or v0.23.0 deployment without a scheduler, keep your local Compose
customizations; these instructions do not qualify a scheduler migration.

The backup scheduler is an optional long-running sidecar,
`enclosure-backup-scheduler`. It takes two kinds of backup, keeps a catalogue
of them, copies each one to remote targets you choose, and deletes old copies
according to your retention rules. It is off by default. Nothing changes on an
existing install until you enable a backup class.

The one-shot runner in [Optional scheduled state backups](#optional-scheduled-state-backups)
(`SCHEDULED_BACKUP_*`, started by a host timer) still works.
Use one or the other.

### Backup classes

| Class | Contains | When it runs |
| --- | --- | --- |
| `config` | `config.yaml`, runtime overrides, profiles, bay mappings, SAS fabric aliases and the bay detail cache. No History, SSH keys, TLS trust or known hosts | A short while after configuration changes |
| `full` | `config` plus History and, with `include_keys`, local SSH keys, TLS trust and known hosts | On a cron schedule |

Both classes are encrypted with the same passphrase file as scheduled backups
and are checked (decrypted and preflighted) before they are catalogued.

#### Config backups on change

The main UI and the Admin service record each configuration save in a change
journal: mapping and alias edits, system add, edit and remove, storage views,
profiles, runtime-behaviour overrides and restores. The scheduler waits until
edits stop for `debounce_seconds` and then takes one backup of the whole burst.
A steady stream of edits still gets a backup after `max_delay_seconds`. If a
burst nets out to no change (you changed a value and then changed it back), no
backup is taken.

Recording a change never fails or slows the save. If the journal cannot be
written, the UI logs a warning and the save goes ahead.

#### Full backups on a schedule

New policies in Admin include local keys and trust in encrypted Full backups,
including remote copies. An existing policy without `backups.full.include_keys`
keeps leaving them out. Use **Backups → Edit settings** to opt in or out, then
restart the scheduler. For a hand-written policy set `include_keys` explicitly.
Without the passphrase the job stops. It never falls back to a plain backup.
Before going back to v0.24.10, remove `backups.full.include_keys` or restore the pre-upgrade `config.yaml` so the scheduler can start.

The list shows which groups each copy holds. An unreadable key leaves its group
out and raises a warning. Manual exports stop instead: check file access or
clear the group. With the non-root overlay, check that `APP_GID` can read the
files and traverse their folders. Do not make keys public. Separate secret
mounts and external stores stay outside the backup.

`schedule` is a five-field cron expression (`minute hour day-of-month month
day-of-week`) or one of `@hourly`, `@daily`, `@midnight`, `@weekly` and
`@monthly`. Ranges (`1-5`), lists (`1,15`) and steps (`*/15`) work, and Sunday
is `0` or `7`. When both day-of-month and day-of-week are set, either one
matching runs the backup, as in classic cron. A field that starts with `*`
(such as `*/2`) counts as not set, so `0 3 */2 * 1` runs only on Mondays that
fall on an odd day of the month. Times are in the container's
time zone, set with `TZ` (default `UTC`).

#### Full backup archive format

`full.archive_format` chooses how a full backup is packed. Both formats are
encrypted with the passphrase file and checked before they are catalogued.

| `archive_format` | Packing | Restores on |
| --- | --- | --- |
| `tar.zst` (default) | tar + Zstandard level 3 (two threads), sealed in 1 MiB AES-256-GCM chunks (`.tar.zst.enc`) | This app version and later only |
| `7z` | 7z, LZMA2, one thread, AES-256 | Same or newer app version, and any 7-Zip |

> **Upgrade note.** New FULL backups use `tar.zst` by default. An older app
> version cannot restore them, and plain 7-Zip cannot open them. Existing `.7z`
> backups keep restoring as before. To keep making `.7z` FULL backups, set
> `BACKUP_FULL_ARCHIVE_FORMAT=7z` (or `backups.full.archive_format: 7z` in
> `config.yaml`). The same variable sets the one-shot `enclosure-backup` job's
> format. In the admin Backup page, pick `7-Zip (.7z)` as the file format
> before exporting an encrypted backup that includes history.

File-backed FULL backups have no fixed size ceiling for the history database or sealed segments.
Set `BACKUP_MAX_BYTES` to a positive byte count to limit both the packed file and the sum of
its expanded payload bytes. Leave it blank to use available disk space. Restore checks space
in the staging folder before extraction and verifies the member list, sizes and SHA-256 hashes.
Small manifest and settings parser limits and compression-ratio checks still apply. Older
versions may reject a backup that exceeds their size limits, including portable 7z backups.

`tar.zst` is much faster for a large history database. On a synthetic 2 GiB
history database (4 CPUs):

| | `7z` | `tar.zst` |
| --- | --- | --- |
| Create | 541 s | 17 s |
| Inspect, verify or extract (each) | 53 s | 33 s |
| Size | 264 MiB | 288 MiB |
| Peak memory (create) | 193 MiB | 95 MiB |

These are whole production operations measured with
`scripts/benchmark_full_backup.py` when it still gave each phase a flat 1 GiB
address-space limit. They have not been rerun since. The script now limits each
phase to the address space its worker inherits from the benchmark process plus
1 GiB. Its report names that 1 GiB as `per_phase_address_space_budget_bytes`
and records, for each phase, `address_space_inherited_bytes` and the
`address_space_limit_bytes` the phase ran under (null when the phase did not
finish). The older field `per_process_address_space_limit_bytes` is kept and
equals the budget, not the limit.

Each 7z step gets at least 10 minutes, or one second per 512 KiB of work, whichever is longer. Creation uses the staged input size; listing uses the packed archive size. Verification and restore extract members with a budget based on the larger of the packed size and the validated total expanded size. Even reading just the manifest may require decoding an entire solid block. There is no four-hour cutoff. The export log and `truenas_jbod_ui_backup_7z_deadline_seconds` metric report the create budget.

The `tar.zst` file checks every 1 MiB chunk before using it, so a wrong
passphrase, a damaged or truncated file, or reordered data is refused before
anything is restored. Restore it through the admin restore path like any other
backup. Run the benchmark yourself with
`scripts/benchmark_full_backup.py --size-gib 2 --allow-large --output-root DIR --format tar.zst-stream`.

### Configure

Put a `backups` section in `config.yaml`. Environment variables override single
values, and `BACKUP_TARGETS_JSON` replaces the whole target list.

```yaml
backups:
  config:
    enabled: true
    debounce_seconds: 30
    max_delay_seconds: 600
    local_keep: 30
    remote_keep: 90          # null means no count limit
    remote_max_age_days: null
  full:
    enabled: true
    include_keys: true
    schedule: "0 3 * * *"
    archive_format: tar.zst  # default; see "Full backup archive format"
    local_keep: 14
    remote_keep: null
    remote_max_age_days: 90
  targets:
    - target_id: office-nas
      label: Office NAS
      provider: s3
      endpoint_url: https://nas.example.test:9000
      bucket: jbod-backups
      root: jbod
      access_key_id_file: /run/backup-secrets/archive_s3_access_key_id
      secret_access_key_file: /run/backup-secrets/archive_s3_secret_access_key
```

| Environment variable | Overrides |
| --- | --- |
| `BACKUP_CONFIG_ENABLED`, `BACKUP_FULL_ENABLED` | `enabled` |
| `BACKUP_CONFIG_DEBOUNCE_SECONDS`, `BACKUP_CONFIG_MAX_DELAY_SECONDS` | debounce |
| `BACKUP_FULL_SCHEDULE` | `full.schedule` |
| `BACKUP_FULL_ARCHIVE_FORMAT` | `full.archive_format` (`tar.zst`, the default, or `7z`); also the one-shot `enclosure-backup` job's format |
| `BACKUP_CONFIG_LOCAL_KEEP`, `BACKUP_FULL_LOCAL_KEEP` | `local_keep` |
| `BACKUP_CONFIG_REMOTE_KEEP`, `BACKUP_FULL_REMOTE_KEEP` | `remote_keep` (`none` for no limit) |
| `BACKUP_CONFIG_REMOTE_MAX_AGE_DAYS`, `BACKUP_FULL_REMOTE_MAX_AGE_DAYS` | `remote_max_age_days` |
| `BACKUP_TARGETS_JSON` | the whole `targets` list, as a JSON array |
| `BACKUP_ARCHIVE_PASSPHRASE_FILE` | passphrase file (falls back to `SCHEDULED_BACKUP_PASSPHRASE_FILE`) |

A scheduled FULL includes the history database and keeps `14` local copies by
default (one daily copy for two weeks). Local FULLs that still match their
catalogued size and SHA-256 when the scheduler re-reads them gradually replace
the standalone daily, weekly and monthly history-sidecar snapshots. In one
backup run the scheduler content-checks at most 14 local FULLs, newest first,
counting the ones grooming's kept-copy check (below) already read in that run;
those are reused, not read again. Every check counts toward that limit whether or not it
matches, so damaged copies lower the credit instead of causing more reads. A FULL that is missing or has
the wrong size earns no credit; one whose SHA-256 no longer matches also earns
none and is marked unverified, and the status file stops naming it as the
verified FULL. The
scheduler retains enough older sidecars that the two sets still provide at least
14 copies during cutover; after 14 usable local FULLs exist, no sidecar copy is
needed for that floor. A lower customized FULL retention therefore leaves the
remaining sidecars in place. Cleanup considers only exact older history snapshot
names; newer files, unrelated files, links and every scheduler archive,
including preserved/pinned archives, remain untouched. Until a catalog-verified
FULL containing history exists, every standalone history snapshot remains and
the history service continues making them. This avoids two permanent backup
sets without reducing the existing 14-copy default.

A mistake stops the scheduler with one plain sentence per problem that names
the key and where it came from, for example
`BACKUP_CONFIG_LOCAL_KEEP in the environment must be 1 or more.`

Target credentials are never written inline. Every secret is a path to a file
(`password_file`, `private_key_file`, `private_key_passphrase_file`,
`access_key_id_file`, `secret_access_key_file`) under the read-only
`./config/backup-secrets` mount (`/run/backup-secrets` in the container). An
inline `password` or `secret_access_key` is rejected.

### Editing from the admin Backups page

**Edit settings** on the Backups page edits the same `backups:` section. The
admin checks the whole section with the scheduler's own rules before saving,
writes `config.yaml` atomically, refuses the save when the file changed since
the editor opened, and records a `backups.policy.save` entry in the config-change
journal. Restart the scheduler to apply a save:
`docker compose restart enclosure-backup-scheduler`.

- Values set in the environment (the table above) are locked in the editor,
  show the value the scheduler uses, and name their variable. When
  `BACKUP_TARGETS_JSON` is set, targets are read-only. Compose passes the same
  `BACKUP_*` variables to the admin container as to the scheduler, so both see
  the same overrides.
- Credentials stay file-only. For each `*_file` setting the editor shows only
  "Secret file present", "missing or not private", or "not set"; it never shows
  or returns the path or its contents. To replace a secret, put the new file
  under `./config/backup-secrets` (mode `600`) and enter its container path,
  for example `/run/backup-secrets/archive_sftp_key`. The path must be inside
  `/run/backup-secrets` and cannot be the archive passphrase file. Leaving the
  field empty keeps the current file.
- Each secret file belongs to one target credential. The editor refuses a path
  that another target or another field already uses, including the S3 keys, so
  one target cannot send another target's secret to its own server. Targets
  that already share a file in `config.yaml` keep working until you name a
  secret path again.
- Renaming a target keeps its secret files. Changing where it points (provider,
  host, port, user name, share, bucket, endpoint and similar settings) means you
  must name new secret files or clear them; entering the old path again is
  refused, so a saved credential is never sent to a new server by accident.

### Targets

| `provider` | Encrypted in transit | Notes |
| --- | --- | --- |
| `sftp` | Yes | Needs `known_hosts_path` and a key or password file. With `trust_on_first_use`, a new host key is saved in the scheduler's own state folder and `known_hosts_path` is only read. Use SFTP for "SCP" |
| `ftp` | Only with `use_tls: true` | Plain FTP is allowed and labelled unencrypted. The archive itself is always encrypted. Uploads check the remote size only; the target test and the backup's details say so until **Verify** downloads it and matches size and SHA-256 |
| `smb` | With `smb_encrypt: true` | Needs `share` |
| `s3` | By default (HTTPS); no with an `http://` custom endpoint | S3 and compatible stores: `bucket`, `region`, optional `endpoint_url`. When the store's checksum (ETag) matches the bytes sent, nothing is read back and the backup's details say "Checked by the provider's checksum at upload"; otherwise the upload is read back and hashed. Earlier versions recorded both cases the same way, so an S3 copy recorded as read back says "by the provider's checksum or by read-back". So does any remote copy recorded as read back whose record does not name the provider that took the upload (copies made by earlier versions): the target's current provider does not decide it. Each says so until **Verify** downloads it and matches size and SHA-256 |
| `nfs` | No | Needs the NFS overlay below |
| `filesystem` | n/a | An absolute path, for example a mounted USB disk |

If an FTP download breaks after it starts (for example because the file is
larger than recorded, the local write fails, or the data channel closes
uncleanly), the scheduler drops that connection. The next command signs in
again with the same security settings and folder, restoring data encryption for
FTPS. The same happens when the server ends the session (reply 421). S3
readback reports a connection, incomplete-stream, clock-skew, sign-in, account,
or bucket failure for the location, not as evidence that a particular object is
missing.

If the connection to a target is lost while a clean-up deletes a copy there, the
clean-up leaves that target alone for the rest of the run and goes on with the
others. The next clean-up tries again.

If a `filesystem` target's folder has been on a disk of its own and is later on
the app's disk, that disk probably isn't mounted. The scheduler then stops
copying and cleaning up there and says so on the Backups page and in `/healthz`,
instead of filling the server's own disk with copies that look like offsite
ones. Mount the disk and restart the backup scheduler. A new, empty disk in the
same place works without further steps. To keep copies on the app's disk on
purpose, change the target's folder. The scheduler can't notice a disk that it
has never seen mounted, or a folder that falls back to a third disk.

A `filesystem` target must be a different place from the local archive
(`BACKUP_ARCHIVE_DIR`, `/app/backups/archive` by default). The scheduler refuses
a root that is the local archive, sits inside it, or contains it, including
through a symlink or a bind mount of the same directory. Otherwise remote
retention could delete the only copy of a backup that local retention keeps.
When a filesystem target is in use, `BACKUP_ARCHIVE_DIR` must be an absolute
path. If the target's path cannot be inspected at startup (for example a stale
mount or a permission error), the scheduler logs a warning and still runs local
backups. It will not use that target until the check passes. A target path
that does not exist yet is compared by name and is not an error at startup.

Give each `filesystem` destination its own folder. If existing destinations
spell one folder two ways, for example with and without a trailing slash,
the scheduler refuses the second. Before changing its folder or disabling it,
save any copies marked **Keep** only there somewhere else. The first
location's cleanup may otherwise remove them.

The scheduler checks the folder before copying, listing or removing a backup.
If the folder changes during that step, the step stops. The local copy stays
in place and the other destinations still get their copies. The next step or
run can use the share again once it is back.

### Retention and preserve

Clean-up runs after every backup, and you can preview and start it from Admin.
One rule decides every deletion: **a copy may go only when enough newer copies
of the same class in the same place contain everything it contains.** Settings
and FULL backups are judged separately, and so is each location. Two backups
that each hold half of the old one do not replace it.

- **How many is enough:** N with `local_keep` or `remote_keep` set to N, and
  three once a copy is older than `remote_max_age_days`. With both set, either
  is enough. With a count limit, at most N ordinary copies stay for each
  different set of contents.
- **Newer means made later,** not dated later. So the newest backups stay, also
  while the clock is wrong and after it is put right.
- **Each History counts for itself.** After a loss, or after you restored the
  wrong backup, N copies of every History stay in each place. To let the usual
  limits remove the others, first make sure that the right History is in use and
  choose **Keep** on any copy you want for good. Then run
  `docker compose exec enclosure-history python -m history_service.recovery acknowledge`,
  or choose **Start over** if the Backups page offers it. The next full backups
  then replace the others.
- **A restored backup that doesn't say which History it holds is the exception.** That is
  so if the History in it was begun by an older version, or if someone had started over.
  If you restore one by mistake, the new full backups can push out those of the right
  History. Choose **Keep** on the right History's backups before you restore, or at
  least before the next full backup.
- **Full backups that don't say which History they hold,** because an older version made
  them or you started over, go only if the newer ones aren't dated earlier. After
  a clock error up to N of them can stay longer, until the date has passed them.
  If a copy's details were lost or could not be saved, for example because the disk was
  full, it never replaces a copy whose History is known.
- **What a copy contains** is recorded when its archive is checked, not taken
  from the selection. History counts only if the copy inside the archive did
  not need recovery and has at least one reading or event. A new History that
  replaced a lost one counts only after you
  [[start over|History-Maintenance-and-Recovery#the-earlier-history-is-gone]].
  Only such a FULL can replace History's own daily and
  weekly copies.
- **Unknown contents never replace anything.** To remove a copy with unknown
  contents, each replacement must hold every group seen in that class and
  place, and at least Config, plus History for a FULL. Backups from before this
  rule count for Config, and for History if their details say so. Their
  optional files are not counted.
- **When older copies stay because of what they contain,** the Backups page says
  so. If the newest backup in a place lacks something an older one there has, it
  names the place and what is missing. If no older copy with it passed its last
  check, it says that instead: run **Verify** to see whether one can be used. It
  also says how many older copies stay listed because newer ones are not known to
  contain everything they had. This is a
  notice, not a problem: `/healthz` does not change. If you removed a file on
  purpose, you can ignore it. The older copies and the notice stay until newer
  backups contain that file again.
- **When backups fall behind, fail, or lose their last usable History copy,**
  `/healthz` and the Backups page report it from one shared rule. The
  backup-scheduler card in Admin covers the scheduler's own backups only, not a
  failure of the separate one-shot job. An enabled full backup class with no success for more
  than one missed scheduled run plus a margin derived from its cron plan is
  shown as late (yellow) with the time since its last success; a new setup
  before its first run, a switched-off class, a restore pause, a host that
  caught up after one missed night, and Daylight Saving Time changes do not
  trigger it. A recorded failure from either the backup scheduler or the
  one-shot scheduled full job (`SCHEDULED_BACKUP_STATUS_FILE`) degrades health
  until a later success clears it, while the one-shot job's age is shown as a
  neutral note without calling it late. If every catalogued full backup known to
  contain History in enabled locations failed its last check and no verified
  copy with unknown contents exists, health reports it once until a usable copy
  exists or passes **Verify**.

Some copies are never deleted:

- A preserved (pinned) backup is never deleted and does not count toward keep-N.
  Preserve one before an upgrade or migration and give a reason.
- The newest copy of each class at each location that passed its last
  completed check is always kept. For an FTP copy that check can be the
  upload's size check, and for an S3 copy the store's checksum; its Verified
  column says so until **Verify** re-reads it.
- Only catalogued copies are deleted. Files you put in the archive folder
  yourself are left alone.

A preview reads only the catalogue. When you apply it, the rule is worked out
again and only copies allowed by both are deleted, so it can delete fewer than
it listed but never more. Before anything goes, a newer copy that replaces it
is read back and must match its recorded size and SHA-256. If several copies go
because of their age, or a copy that was relied on failed its check, all three
replacements must match. A copy that does not match is marked unverified and
replaces nothing. A missing copy is marked only if another one there matches,
because an empty mount says nothing about the files. The clean-up result
and the backup page's "Last clean-up" status line both say how many copies were
marked unverified, even when the clean-up otherwise finished, in the same words
("3 of the copies it kept failed the size and SHA-256 check and were marked
unverified."). The clean-up result also says how many planned deletions were
not carried out, because those copies are still needed or were not checked this
time, and what to do next: run Verify on the copies marked
unverified, then clean up again if they pass, or back up again to replace them
if they do not. In the clean-up dialog that result is shown in the problem
colour, directly under the plan's introduction, which changes to say the
copies were in the plan rather than that they will be deleted.

Because a clean-up reads kept copies back first, a manual clean-up can take
minutes. The admin service waits up to 10 minutes in all for its answer, so it
replies well before the page's own 15-minute limit.

- If the backup service's result arrives, the dialog shows it.
- If the backup scheduler cannot be reached (no socket, the connection is
  refused or times out, or the wait ran out before the request was made),
  nothing was sent. The API answers 503 with the fixed state
  `cleanup_not_sent`, and the page says "Clean up did not start: The backup
  scheduler service is not available." A 503 without that state, such as one
  from a proxy in front of the admin service, gets the message below.
- In every other case (the wait ran out, the connection broke while sending or
  receiving, or the answer was not a clean-up result or a refusal), and when
  the page itself stops waiting or gets an error that does not decide the
  outcome, the dialog and banner say, in the warning colour: "No answer came
  back for this clean-up. It may have run, may still be running, or may not
  have started. Reload this page in a few minutes and check Last clean-up
  before starting another." The page asks nothing more for that clean-up, and
  no later list refresh changes this message; it stays until you close the
  dialog or start something else. The "Last clean-up" line shows the most
  recent clean-up the backup service recorded, which is not necessarily this
  one.
- While a clean-up runs, the status line says "A clean-up is running."

A clean-up started while a backup or another clean-up is running does not
start and deletes nothing; the dialog says so and asks you to open Clean up
again after it finishes.

A copy that has been unverified for more than 24 hours since it was made is
read again, up to three per location in each run, starting with the ones not
tried for longest. If it matches, it counts as verified again. If it is damaged
it is deleted, and if it is missing its entry is removed, but only when a newer
copy that contains everything in it matches in the same run. Otherwise it stays
and the result names it. The one exception is a copy that was read, is damaged
or missing, and had something that the newer copies there lack: it only counts
in the notice above. A copy that cannot be read is always a failure. A settings
backup does not download a FULL again for this. It repeats what the last read
found, and the next FULL backup or clean-up from Admin reads the copy again.

Local copies are hashed in place. A remote copy is downloaded, up to its
recorded size, and the remote folder is never listed. Besides the retries above,
one run reads at most three copies per class and location. Nothing is remembered
between runs, so every run with something to delete can download a large FULL
again. The result names the location and one of these reasons when a check did
not finish, and the copies that depend on it stay:

- `keeper-unreadable`, `keeper-unverifiable`, `keeper-readback-failed` or
  `keeper-check-failed`: a copy could not be read;
- `keeper-all-missing`: none of the copies tried was there;
- `keeper-check-budget-exhausted`: three reads did not confirm enough copies;
- `keeper-scratch-capacity`: no room for the download, see below.

One bad copy does not stop the clean-up of others. A failed connection or
sign-in stops it for that location.

The download is staged in one private `keeper-check-*` directory under the
scheduler state directory and deleted as soon as it is hashed, so the extra
disk space at any moment is one archive. The transports have no way to hash a
download without storing it. Before each remote readback grooming removes any
`keeper-check-*` directory a killed run left behind, and refuses with
`keeper-scratch-capacity` unless the state directory's filesystem has room for
the archive plus 64 MiB. In the published Compose layout the state directory
shares a filesystem with the local archives.

### Deploy

Add `backup-scheduler` to `COMPOSE_PROFILES` in `.env` to include it in future updates.
Run these from the Compose folder. `backup_uid` must be the user the scheduler
runs as: `0` with the base file, or your `BACKUP_UID` (default `1000`) with the
non-root overlay. The status directory must be owned by that user, as for the
one-shot runner, or every backup fails before it starts.

```bash
backup_uid="${BACKUP_UID:-0}"
app_gid="${APP_GID:-10001}"
sudo install -d -o "$backup_uid" -g "$app_gid" -m 0700 ./backups
sudo install -d -o "$backup_uid" -g "$app_gid" -m 2750 ./backup-status
sudo install -d -o "$backup_uid" -g "$app_gid" -m 2770 ./backup-journal ./backup-api
docker compose up -d enclosure-backup-scheduler
```

If `./backup-status` already exists for the one-shot runner, keep its owner;
both writers must run as the same user.

Folders and permissions (all in the shared application group `APP_GID`):

| Folder | Mode | Written by | Read by |
| --- | --- | --- | --- |
| `backup-journal/` | `2770`, files `0660` | UI, admin, scheduler | scheduler |
| `backup-status/` | `2750`, files `0640` | scheduler | UI (`/healthz`) |
| `backup-api/` | `2770` | scheduler (Unix socket) | admin |
| `backups/` (archive and catalogue) | `0700` | scheduler | scheduler |

The setgid bit keeps new files in `APP_GID`. The journal files are created
`0660` explicitly, so the UI, the Admin service and the scheduler can all
append to them even when they run as different users.

The scheduler serves its API on a Unix socket that only the Admin service
mounts. It publishes no port. The admin UI calls it through
`/api/admin/backups/*`, with the same authentication and origin checks as the
other admin routes.

### NFS targets

Mounting NFS needs `CAP_SYS_ADMIN`, so it is a separate opt-in overlay that
grants the capability to the backup scheduler only:

```bash
docker compose -f compose.yaml -f docker-compose.backup-nfs.yml \
  up -d enclosure-backup-scheduler
```

The share is mounted for the length of one job and unmounted afterwards. The
image includes `nfs-common` for `mount.nfs`. Use NFSv4
(`mount_options: nfsvers=4.2`) so no `rpc.statd` is needed. The overlay also
turns off Docker's default AppArmor profile for this container, because that
profile blocks mounts. The scheduler must run as root (the base default
`BACKUP_UID=0`) to use the capability. No other service gains a capability; a
CI contract test checks this.

### Health

A failed backup, or a failed copy to a remote target, is reported on the main
UI's `/healthz` as `degraded` with a reason such as
`Backup target Office NAS degraded: ...`. It never makes `/healthz` return
503. The next successful run clears it. If the copy of a full backup failed,
only the next full backup that reaches the target clears it, not a settings
backup. If full backups aren't scheduled, start one yourself: in Admin, open
Backups and choose `Back up now` under Full backups. Earlier releases didn't
record which backup failed. After an upgrade, such a failure therefore stays
until a full backup reaches the target, even if a settings backup caused it.
`The earlier History is gone` is reported the same way, until you
[[restore it or start over|History-Maintenance-and-Recovery#the-earlier-history-is-gone]].

### Admin API

All routes are on the Admin service under `/api/admin/backups`: list the
library, show one backup and the changes it captured, verify (re-read and
re-hash), download, preserve and unpreserve, restore (the same inspect-then-
import flow and passphrase headers as an uploaded backup), run a backup now,
preview and apply grooming with a one-time plan token, and test a target.
Artifact and library routes use opaque backup ids; they do not accept or return
an artifact file path. Policy routes accept target paths and secret-file paths,
but secret-file paths and credential contents are never returned.

A Verify answer and the backup's details carry an `outcome`: `matched` (the
copy was read back and matched its size and SHA-256), `mismatch` (it was read
and did not match, or a local copy is gone; it stops counting as verified), or
`not_read` (the copy could not be opened or read, so nothing was checked and
its verified status, restore and clean-up treatment are unchanged). The page
words the last case as "could not read the copy, nothing checked". Results
saved by earlier versions have no outcome. A saved result that reports success
beside any outcome other than `matched`, or beside a malformed outcome,
contradicts itself: the list and the details show it as not passed, with no
outcome.

Verify and download of a remote copy stage it in a private `backup-fetch-*`
directory under the scheduler state directory and delete it afterwards. If
that deletion fails, the Verify result still stands and the scheduler log says
so. The next remote fetch deletes such a directory when it belongs to the
scheduler's account, no running fetch holds it, and it holds only the fetched
file and the marker its fetch wrote. An empty directory, or anything else, is
left in place and counted by reason in the scheduler log. While four or more
of these directories that aren't empty are left, Verify and download of remote
copies are refused before anything is downloaded, with the count in the answer
(`not_read` for Verify); remove them from the state directory to continue.
Empty ones hold no copy and never block a download. Earlier versions left them
behind when the state directory was on NFS or an older ZFS.

The state directory must be a real directory (not a link) owned by the
scheduler's account and not writable by other accounts; otherwise Verify and
download of remote copies are refused with a message that says so. Making,
checking and removing these directories happens inside the directory the
scheduler opened and checked, while it holds the `.backup-fetch.lock` file
there, which every scheduler process sharing the directory also takes.

## Create a debug bundle

Use `Debug Bundle` to capture selected local state for support inspection. It creates a standard archive and cannot be imported as a backup. Capture can stop and restart the UI and history sidecar.

Choose the scrubbing controls before capture:

- `Remove passwords and keys` removes recognized secret values. Keys and trust files are always excluded. Hosts, users and paths get aliases, including those of BMCs and backup targets. Each saved SSH command becomes a placeholder that names only the program, for example `REDACTED-COMMAND (zpool)`. Bundles made by v0.24.9 and earlier can still contain passwords typed into saved SSH commands.
- `Remove disk serial numbers` replaces serial numbers, WWN, LUN and GPT IDs, SAS addresses and multipath names with the same alias in every file, also inside notes; bundles made by v0.24.8 or earlier can still hold these values, and `debug/README.txt` lists what a search can't find, so look through every bundle before you share it.

Scrubbing is bounded. Inspect the archive before sharing it. Do not include private keys, trust material, or unreviewed logs unless the recipient needs them and you intend to disclose them.

## Export an enclosure snapshot

`Export Snapshot` in the main UI creates one self-contained HTML file for the selected enclosure or storage view. Its `Redact sensitive IDs` option applies bounded aliases and masks but leaves some operational text and hardware fields intact. Redacted snapshots made by v0.24.9 and earlier can still contain real serial numbers and disk IDs; v0.24.10 fixes this. Review the file before sharing it.

A snapshot is not a backup and does not contain the full application state. See [[History and Snapshot Export|History-and-Snapshot-Export]].

## Clean up history safely

Before purging or adopting history:

1. Export a full backup if the rows may matter later.
2. Confirm the source and target saved system IDs.
3. Use previews or the least destructive action available.
4. Verify the result in the history drawer or dashboard.

See [[History Maintenance and Recovery|History-Maintenance-and-Recovery]].

## Related pages

- [[Admin UI and System Setup|Admin-UI-and-System-Setup]]
- [[History Maintenance and Recovery|History-Maintenance-and-Recovery]]
- [[Demo and Offline Workflows|Demo-and-Offline-Workflows]]
- [[History and Snapshot Export|History-and-Snapshot-Export]]
- [[Architecture and Services|Architecture-and-Services]]
