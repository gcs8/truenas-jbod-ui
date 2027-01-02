# History maintenance and recovery

Use the admin maintenance tools when a saved system is deleted, renamed, or rebuilt under a new `system_id`. Do not edit the SQLite database by hand.

## Back up history before changing it

Create a `Full Backup` in Admin before any destructive cleanup. Include the history database and any configuration, profiles, mappings, or cache files needed for recovery.

If you are unsure whether to purge or adopt history, stop and export the backup first.

## Choose a delete action

The `Existing Systems` panel provides two delete actions.

### Delete

`Delete` removes the saved configuration entry and leaves matching history rows in place. Use it when you plan to recreate the system with the same ID or adopt its history into another saved system.

If you recreate the system with the same `system_id`, the old history continues to match it.

### Delete with Also delete its history

Checking `Also delete its history` before selecting `Delete` removes the saved configuration entry and deletes matching history rows. Use it only when you want a clean start and no longer need that history.

Segmented history operations fail closed because these delete, purge, and adopt actions do not rewrite immutable segments. Use the version-checked recovery tools in [Segmented history v2](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/SEGMENTED_HISTORY_V2.md) and publish a complete replacement catalog generation.

## Purge orphaned data

Use `Preview Orphan Purge` when a system no longer exists in `config.yaml` and you no longer need its history.

The action removes rows only for `system_id` values that are absent from the saved configuration. It does not remove rows for active saved systems.

## Adopt removed system history

Use `Move history` after renaming a saved system or recreating the same appliance under a new ID.

1. Select one orphaned source `system_id`.
2. Select one current saved target `system_id`.
3. Run the adoption.
4. Verify the target in the history drawer or history dashboard.

Adoption rewrites history ownership for the whole source system ID. Use it for a change such as `old-system-id` to `replacement-system-id`, not for an individual disk move.

Disk-oriented metrics can already follow a physical disk between locations when the read path has a strong disk identity. Slot events remain local to the slot where they occurred. Use adoption when the saved system ID itself changed.

## Leftover staging artifact

Segmented recovery can report unexpected files named like `.<hot-name>.segmented-*.sqlite3`, `.rotation-catalog-*.json`, or `.segment-*.sqlite3`. Migration recovery reports every unreferenced `.segment-*.sqlite3` temporary artifact. A matching filename does not prove the migration or rotation process owns the file.

1. Stop or otherwise quiesce the history service and every history writer or maintenance job. Run `COMPOSE_PROFILES='*' docker compose down` for the deployment and stop any writers outside Compose separately.
2. Record the exact path and metadata for each reported file.
3. Inspect the pending activation journal and active `catalog.json`.
4. Prove that the reported file is not journal-referenced and not catalog-selected.
5. Remove only the named path after proving it is unreferenced.
6. Rerun dry-run recovery without `--apply`.
7. Review the proposed action before applying recovery.

Never use wildcard deletion in the history directory. Leave every other hot database, catalog, staging file, rollback file, journal, and segment untouched. If ownership or catalog membership is unclear, keep the file and stop. Filename, age, and parseable contents are not proof of ownership.

## Read the history dashboard diagnostics

The history dashboard reports failures as plain sentences. The raw exception
text, which can carry URLs, file paths, and appliance replies, stays in the
service logs.

| Cell | What it means |
| --- | --- |
| `Last error` | A collection pass failed. The text stays generic on purpose. |
| `What went wrong` | The classified reason for that failure, such as not reaching the main UI, a request timeout, or a rejected request with its status code. |
| `Last known skipped scopes` | Each system or enclosure that was not recorded when it was last scanned, and why: its inventory could not be read, or its bay map is not trustworthy (for example SSH commands needed for the bay map failed). A scan of every system replaces the whole list. `Quick refresh` and the first collection after the service starts read only the selected system, so an entry for another system, or a storage-view failure, stays listed from the last scan that saw it. `none` means every scope was recorded. A failed optional SSH command, such as `lsscsi -g -t` on a UNVR, does not skip a scope. `/healthz` carries the same list as `collector.last_skipped_scopes`. |
| `Failed disks` | How many disks SMART last reported as failed. A result that could not be read again says so, with the time it was read. `not read` means that no complete SMART reading exists yet, or that History could not look up the failed disks when it started. |
| `Backup error` | The last snapshot attempt failed, named in plain words: a full disk, an unwritable backup directory, or a read-only database. |
| `Cleanup error` | The last retention pass failed, named in plain words (read-only database, full disk, missing permission). Retention selects each batch with a bounded subquery, so any `HISTORY_RETENTION_BATCH_SIZE` works; a very large value only makes each cleanup transaction longer. |
| `Cleanup waiting` | Retention is holding off because no recent backup exists. |
| `Cleanup resumes by` | The deadline after which retention prunes anyway. Segmented History shows `Health degrades at` instead: it never prunes without a backup. |
| `Full refresh available` | When the next manual full refresh is allowed, instead of a refusal after the fact. |

On ESXi, `storcli_missing` means History skipped the bay map because StorCLI
is not installed. History keeps the last known disks and their SMART readings
at the original observation time. Other systems still update the failed-disk
count and maximum temperature. This skip alone does not degrade health if
History can record another scope and already holds both failure and temperature
evidence for those disks. If every scope has this skip on a full pass,
`/healthz` reports `degraded` and explains why no bays could be read; a Quick
refresh does not overwrite fleet health with that message. If History restarts
or lacks carried-forward SMART or temperature evidence while previously
recorded ESXi disks cannot be read, it leaves the affected fleet SMART evidence
time empty and reports `degraded` until those disks are read again. A failed
BMC read on the same host also degrades health (`bmc_untrusted`), and History
skips the bay map if a bay that only the BMC can report was not read. To restore
the map, install the matching Broadcom StorCLI VIB and, on ESXi 8, reboot the
host.

### Failed disks that cannot be read

History remembers each disk that SMART last reported as failed: its
identifiers, when it was read and where it was seen last. The disk keeps
counting as failed, also after History restarts, until one of these happens:

- the disk is read healthy (`PASSED`, `PASS`, `OK` or `HEALTHY`), in whatever
  bay, enclosure, system or storage view; `UGOOD`, `GHS` and `DHS` from StorCLI
  count, too, and if only predictive errors made it a failed disk, a count of 0
  is enough
- the bay where it was seen last is read and is empty or holds another disk, and
  the disk is not seen anywhere else
- only storage views showed it, and its whole system is read without it: every
  source answers, no bay is unknown, and every disk has a name or is healthy
- its system is removed from the configuration

A bay, enclosure or host that does not answer changes nothing, and neither does
a word without a clear result, such as `UNKNOWN`, `N/A`, `SMART Disabled` or
`STANDBY`. `/healthz` is then `degraded`, and its `detail` and the
`Failed disks` cell say:

```text
1 failed disk has not been read again. This view keeps the result read at 2030-01-01 00:05:00 UTC.
```

The same text can appear for a few minutes after a restart, until the first
collection from every system has read the disk again.

It is the same disk if its LUN ID, WWN or other persistent ID matches, or its
SAS address together with its serial number. Within one system, the same serial
number and model are enough. A different serial number is always another disk.

If two disks of a system have the same serial number and no better identifier,
only their bays tell them apart. Each failed one then belongs to its bay: its
failure ends when that bay is read healthy or empty or holds another disk, and
it does not follow the disk to another bay. History knows that there are two
disks if the collection that reads the failure, or the one before it, read both.

In these cases the data cannot tell what happened, and the failure stays, with
its date:

- An enclosure is missing from the list. It can be switched off, removed or have
  a new ID. If it is gone for good, the failure ends when the disk is read
  healthy elsewhere or the system is removed from the configuration.
- A disk is in the bay, but it has no name and gives no result.
- A disk with only a serial number and model was moved to another system. It
  counts as failed until its old bay is read.
- Two disks with the same serial number and no better identifier, or a disk
  without any identifier, are shown only by a storage view. The failure stays
  until History restarts.

Two disks with the same serial number that were not read in one collection count
as one disk. A healthy reading of the other one then ends the failure.

If History cannot look up the failed disks when it starts, health is `degraded`
and `Failed disks` says `not read` until the next collection.

A failure that an earlier version recorded only in memory is not known after
the upgrade until the disk is read again.

Admin lists the remembered disks under **Failed disks**, newest first and at most
500, with serial number, last bay, system and the time each was read as failed.
The list only shows them. A failed disk that only a storage view shows, without
any identifier, counts but can't be listed. The line under the list says how many
are saved, or that older entries are not shown, and, if it differs, how many the
last collection counted. After a restore the two can differ until the next
collection.

The collector waits `HISTORY_REQUEST_TIMEOUT_SECONDS` (default 45) for
ordinary reads from the main UI. Fresh SMART reads and forced inventory or
storage-view reads wait on the appliance itself and get their own deadline,
`HISTORY_FRESH_REQUEST_TIMEOUT_SECONDS` (default 120, 60 to 900), because a
large CORE system can take over a minute to answer one. The larger of the two
is used, so an older `.env` that still sets `HISTORY_REQUEST_TIMEOUT_SECONDS=20`
does not cut fresh reads short. When a fresh read times out, the log says
`Skipping history SMART metrics for <shelf>: ... timed out after 120s`, and that
shelf gets no second fresh read for one more deadline while the main UI may
still be working on the first; a forced inventory read of that system or shelf
reads the cached inventory instead until then.

The history service `/healthz` answers HTTP 503 with `status: down` if the
history database could not be opened at startup (for example an unwritable
`./history` folder); `reason` carries the plain line from the log. During a
FULL backup, a busy storage lock instead returns HTTP 200 `degraded` with
`history_recovery_required: null` (unknown). If every probe stays busy for
`HISTORY_READINESS_BUSY_GRACE_SECONDS` (default 900, range 1–86400), the
next probe at or beyond that limit returns HTTP 503 with reason
`history_storage_busy_timeout`. Check the backup or restore before restarting.
The timer starts at the first busy probe and resets on a non-busy probe or
process restart. It does not limit how long a backup can run.

If another copy of History, a backup or a restore has the folder locked when
History starts, it waits up to 30 seconds. After that it stops with one
sentence in the log, and the container's restart tries again.

Otherwise the probe answers HTTP 200. Its `status` is `degraded`, with a plain
`detail`, when the last background collection failed, the history database is
read-only, cleanup failed twice in a
row, cleanup of segmented History is overdue for a FULL backup, or earlier history was quarantined and needs recovery. A failed manual
refresh shows in `Last error` but does not make the service degraded. The
Collector card reads `Starting` during the startup grace period, and a scheduled
backup status file with group or world write permission is named in
`Cleanup error` (expected mode `0640`).

When History is degraded, its card on the Admin page shows the same sentence.

If `Cleanup waiting` stays set on **segmented** History, look at the scheduled
FULL backup. Cleanup needs one that succeeded, contains History and is at most
36 hours old (`HISTORY_SEGMENTED_BACKUP_MAX_AGE_SECONDS`), and it uses each
backup once. Check on the admin **Backups** page that FULL backups run and
include History, and that `SCHEDULED_BACKUP_STATUS_FILE` is set to the same
file for History and for the backup job. Nothing is pruned until then, however
long it takes, so the History folder keeps growing. After two cleanup intervals
(two hours by default) health becomes `degraded`; restarts do not begin that
time again. It clears with the first slow collection after a good FULL backup.
The rest of this section is about History in a single file.

If `Cleanup waiting` stays set, fix the backup first: read `Backup error`, check
that the backup directory is writable by the history service and has free
space, then confirm that `Last backup` moves forward. Pruning resumes on its own
once a snapshot succeeds, and no later than `Cleanup resumes by`.

`Cleanup resumes by` is a real deadline across restarts: the moment the wait
started is written into the history database, so restarting the service does
not push it out and does not bring it forward. If that record cannot be read or
written, `Cleanup waiting` says the retention wait record could not be read or
written and nothing is pruned at all until the database is writable again.

## Recover a damaged history database

If SQLite reports the history database as damaged while the service is running
(`database disk image is malformed` or `file is not a database`), collection
stops writing to protect what is left. `/healthz` reports `degraded` with
"History found its database damaged and paused collection. Restore a backup
with History in Admin." The dashboard shows `Collection paused: yes`, and a
manual refresh is refused. Reads stay available. The pause is recorded in a small marker file next to the
database (`history.sqlite3.collection-paused`, holding only a timestamp), so a
restart does not resume writing.

The same state is used when startup had to quarantine an unreadable database
and start an empty one (`Recovery required: yes`). The original file is kept
next to the database as `*.broken-*` and is never deleted automatically.

A FULL restore of **unsegmented** History first checks a private copy of the
live database. If SQLite can read or recover it, the restore replaces it as
usual; a leftover journal or log does not stop that. If the database is
damaged, Admin sets it aside with its journal, WAL and SHM files as
`*.damaged-before-restore-*`, and the restore goes on. It does the same with a
journal or log whose database is missing, and with a database that has an
unfinished journal or a log when there is no space for the private copy. If
collection is paused for damage, it always does this, without the check. Both restore screens list the paths.
These files are never deleted automatically. Keep each set together, and
delete it only when you have checked the restored data and a fresh backup and
need nothing more from the old files.

If such a restore is interrupted, a `.pending` file stays next to the database
and History does not start. Restore the backup again in Admin. That works in
this state, keeps and lists the earlier files, and removes the `.pending` file.
See "If a restore is interrupted" in
[[Backup, Restore, and Debug Bundles|Backup-Restore-and-Debug-Bundles]].
Do not delete it by hand: History could then start with an empty database.

To recover, restore a full backup that includes History on the admin
**Backups** page. As its last step Admin checks the restored database, and if
it is good, ends the pause and any notice about the replaced database. History
records again within one collection interval, without a command or a restart.
This works with and without Docker control. With **segmented** History, Admin
checks the hot database in place unless a journal or nonempty WAL needs a
private copy. If space runs out for that copy, Admin logs a warning and tries
the usual checkpoint instead. When Admin detects damage, it keeps and lists
the database and its logs as `*.damaged-before-restore-*`. If the database, the
catalogue or a segment can't be read, if the app says that History is paused, lost or
needs recovery and nobody has acknowledged it, or if the folder holds a segment that the
catalogue doesn't name, it also keeps the whole earlier segments folder
as `segments.damaged-before-restore-*`, and the database even if nothing is
wrong with the database itself. It renames them, so this needs no extra space during the restore,
but they use their space until you delete them. The same clean-up rule applies. After an interruption,
run the recovery command first if Admin shows it, then follow its instructions.
A restore that fails, is undone or contains no History leaves the
pause as it was. If something is left to do, Admin says so after the restore:

- **The pause marker could not be deleted.** Delete the file Admin names.
- **The restored database could not be checked.** Restore the backup again.
- **The restored History has a notice of its own.** The backup was made after
  an earlier database had been quarantined, so older readings can be missing.
  History records, and the notice stays until you restore an older backup or
  acknowledge it as below.

The commands below are for these cases, and for a database that you replaced
by hand with a known-good copy:

1. Check the database:

   ```bash
   docker compose exec enclosure-history python -m history_service.recovery status
   ```

   `database_check` must read `ok`.
2. Acknowledge the recovery:

   ```bash
   docker compose exec enclosure-history python -m history_service.recovery acknowledge
   ```

   This refuses and changes nothing while the integrity check fails. When the
   check passes, it removes the pause marker and acknowledges a pending
   quarantine. Collection resumes on the next pass. It does not touch
   `*.broken-*` files or history rows, and it adds no network endpoint.

## The earlier History is gone

If the History folder is suddenly empty, for example because a drive or share
wasn't mounted, History starts a new database. The app then says "The earlier
History is gone" and names the date of the newest backup that has it. It looks
for backups made from the same database path, for History's own copies in
`backups/` and for leftover files in its folder. Copies in `backups/` also count
when that folder comes back only after the new database was made. A real first
start shows nothing, and neither does a second copy of History in another folder.

Until you decide, no backup that has the earlier History is deleted because of
newer ones, and neither are History's own older copies. Settings are still
backed up.

1. **Check the folder first.** If it is on a drive or share, mount it and
   restart History. The old database is then back. Readings that went into the
   new one in the meantime are not in it.
2. **Or restore.** Restore the backup with the date in the message on the
   **Backups** page in Admin. If only one of History's own copies is left, stop
   History, put the copy in place as `history.db` and start History again.
3. **Or start over.** Choose **Start over** on the same page. History goes on
   with the new readings, and the usual limits can then delete the older
   backups. To have one for good, choose **Keep** on it first. If History is
   off, start it once; **Start over** then appears. Without Admin, run
   `python -m history_service.recovery acknowledge` in the History container.

The [failed disks](#failed-disks-that-cannot-be-read) that the earlier History
remembered are gone with it, and a restore brings them back. The new History
counts a failed disk once SMART reports it as failed again. **Start over**
changes nothing about those it has found by then.

**Start over** is not offered in two cases:

- **Segmented History without its catalog.** It would not collect, and full
  backups would fail. Restore a backup. To start over instead, remove
  `HISTORY_SEGMENT_CATALOG_PATH` from `.env` and recreate the containers.
  History is then an ordinary one, and **Start over** is there. You can segment
  it again later.
- **History is paused because its database was damaged.** Restore a backup.

Where it is said depends on what each part can see:

| Backups made by | Backups page | Main UI `/healthz` | History page and health | Job log |
|---|---|---|---|---|
| Backup scheduler | yes | yes | yes, from the next start of History if it can see `./backup-status` | no |
| One-shot job | yes, if Admin can see `./backup-status` | no | the same | yes |

An older Compose file may not give `./backup-status` and
`SCHEDULED_BACKUP_STATUS_FILE` to Admin or History. Take them over from the
current `docker-compose.yml`. A History that can't see them says it is fine.

Records from an app version that did not note the database path are no proof
that this History was lost. The backups stay, but the app only says so if there
is another sign, such as one of History's own copies. The next full backup notes
the path.

## Roll back after an incompatible history change

So far every history schema change only adds to the database, and the previous
release can still open an upgraded one. A future release may make a change the
previous release cannot read. Its upgrade notes will say so. Releases after
v0.23.0 refuse to start history on such a database, name the newer schema
version and do not write to the file. v0.23.0 and older have no such check, so
never start them on the newer database.

There are no down-migrations. Put the pre-upgrade backup back before anything
built from the newer release can open it again, then pin back.

From a backup kept on the admin **Backups** page:

1. Leave the admin UI and the backup scheduler running. They serve that page
   and the backup file.
2. Open **Restore** on the pre-upgrade copy. Keep **Pause the main UI and
   history while importing** checked, and **uncheck Start them again
   afterwards**. Otherwise the newer history service reopens the restored
   database and upgrades it again.
3. Set `JBOD_UI_IMAGE` in `.env` back to the release you were on.
4. Run `docker compose pull` and `docker compose up -d` with your usual files
   and profiles, then check history's `/healthz`.

From a copy of the folders:

1. Stop the stack with `COMPOSE_PROFILES='*' docker compose down`, using your usual Compose files and project name.
2. Put the copied `history` folder (and `config` and `data`, if you copied
   them) back in place.
3. Set `JBOD_UI_IMAGE` back, then `pull` and `up -d` as above.

Everything history recorded after the upgrade is lost: samples, slot events
and any maintenance you did in the newer release. That is the accepted cost of
rolling back across such a change. Take the backup before upgrading; see
[[Upgrading|Upgrading#before-you-start]].

## Common procedures

### Rename a system

1. Save the replacement system under the new `system_id`.
2. Delete the old system with `Delete`. Leave `Also delete its history` unchecked.
3. Run `Move history` from the old ID to the new ID.
4. Verify the target system's history.

### Start with no old history

1. Export a full backup if you may need the data later.
2. Check `Also delete its history` and select `Delete` for the saved system.
3. Add the system again.
4. Verify that its new history starts cleanly.

### Remove history from deleted test systems

1. Delete the stale saved system entries without purging.
2. Select `Preview Orphan Purge`.
3. Confirm that only the intended orphaned IDs appear.
4. Run the purge and verify current systems still have history.

## Related pages

- [[Admin UI and System Setup|Admin-UI-and-System-Setup]]
- [[Backup, Restore, and Debug Bundles|Backup-Restore-and-Debug-Bundles]]
- [[History and Snapshot Export|History-and-Snapshot-Export]]
- [[Troubleshooting]]
