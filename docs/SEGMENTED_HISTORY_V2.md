# Segmented history v2

Segmented history is an advanced opt-in. A normal install does not use it and
needs nothing from this page: the history database upgrades itself when the
new image starts. Read on only if you set `HISTORY_SEGMENT_CATALOG_PATH`.

This document defines the long-horizon history layout, migration procedure,
query limits, backup format, and recovery behavior.

## Layout

Segmented history uses:

- one writable hot SQLite database;
- immutable SQLite segments under one private, group-traversable segment directory;
- `catalog.json` as the active-generation commit point;
- `.v1-rollback.sqlite3` as the retained pre-migration rollback snapshot;
- `.migration-pending.json` as the durable operation journal.

The history database and segment directory must share a directory mount. Do not
bind-mount the database file by itself. File mount points are rejected because
they can create independent lock domains across containers or namespaces.

The publisher effective UID must own the hot database. It makes or repairs the
owned segment directory to owner/group inherited from that database with exact
mode `0750`, and atomically publishes immutable segments and `catalog.json` with
the same owner/group and exact mode `0640`. This gives the documented backup UID
read/traverse access through its `APP_GID` supplemental group without granting
write access or world access. Rollback snapshots and pending journals remain
private. A directory owned by another UID or a publisher that does not own the
hot database fails closed; publication does not seize unrelated paths.

The initial implementation uses one segment named `segment-0001.sqlite3` and a
complete catalog named `generation-0001`. The schema validates `tombstones` and
each replacement segment's `supersedes` list. v0.22.2 did not publish later
generations; later-generation rotation shipped in v0.23.0 and its recovery
contract is defined below. Rotation runs only when an operator starts it.

## Bounds

- Segment hard limit: `1,610,612,736` bytes, or 1.5 GiB.
- Intended hot-database operating target: about 2 GiB.
- Query segment limit: 32 selected segments.
- Query row limit: 5,000.
- Segment and hot databases are queried independently. SQLite `ATTACH` is not
  used.
- Range queries preselect segments from catalog coverage. The reader validates
  every timestamp and recomputes chronological coverage from the segment before
  it trusts those bounds.
- A query that could require more than 32 segments fails. It never truncates the
  catalog and returns plausible partial history.

## Runtime configuration

Segmented reads are opt-in:

```dotenv
HISTORY_SQLITE_PATH=/app/history/history.db
HISTORY_SEGMENT_CATALOG_PATH=/app/history/segments/catalog.json
```

Leave `HISTORY_SEGMENT_CATALOG_PATH` unset for a v1 hot-only database. Once set,
a missing, invalid, digest-mismatched, or recovery-pending catalog makes history
reads fail visibly. The service does not fall back to hot-only results.

The following operations fail closed while a segmented catalog is configured:

- v1-only history backup and restore;
- system-history deletion;
- orphan-history purge;
- system-history adoption.

Use schema-v2 full backup/restore for segmented history. Tombstone-aware
maintenance must be available before destructive history maintenance is enabled
again.

The production image packages only these bounded segmented-history CLI entry
points under `/app/scripts`:

- `scripts/migrate_segmented_history.py`
- `scripts/rotate_segmented_history.py`
- `scripts/query_segmented_history.py`
- `scripts/seal_history_segment.py`

Every offline read of a quiesced hot database (migration, rotation, sealing, and
the query CLI) opens it immutable, so it never creates `-wal`/`-shm` sidecars
beside a stopped service's database. The query CLI refuses a hot database that
already has sidecars; pass `--live` to read beside a running history service.
Use `--live` whenever the service is running, regardless of sidecars: a deployment
whose filesystem refused WAL mode leaves none, and an immutable open beside a live
writer skips locking and can return torn or stale rows.

## Kubernetes maintenance

The migration, rotation and recovery examples below use Compose. On Kubernetes,
stop every writer through its controller, suspend scheduled jobs and verify the
pods have terminated. A failed health check does not prove a writer stopped.
Keep writers stopped until checks and recovery finish. Use a one-off Job with
retries disabled, the same image, user, environment and volume mounts as History,
and run `python` with the script and arguments shown after `enclosure-history`.
For configuration restore checks use Admin's mounts and `APP_SERVICE_ROLE=admin`
instead. Inspect the dry run before applying anything. Verify the result before
resuming workloads and schedules.

## Offline migration

Stop or otherwise quiesce the history service. Confirm the SQLite main file has
no `-wal`, `-shm`, or `-journal` sidecar. Before migrating a database retained
from an older release, start it once through the current history service and
stop the service cleanly. That initialization adds the current tables, columns,
and maintenance triggers. Use an offset-aware ISO-8601 cutoff.

The dry run opens the quiesced source read-only and checks SQLite integrity and
the current schema before creating the segment directory or any migration
artifact. An incompatible legacy database is rejected with an instruction to
initialize it through the current history service. Migration never skips a
missing history table.

Dry run:

```bash
docker compose run --rm --entrypoint python enclosure-history scripts/migrate_segmented_history.py \
  --source /app/history/history.db \
  --segments-dir /app/history/segments \
  --cutoff 2026-01-01T00:00:00+00:00 \
  --key-id generation-key-1
```

Apply:

```bash
docker compose run --rm --entrypoint python enclosure-history scripts/migrate_segmented_history.py \
  --source /app/history/history.db \
  --segments-dir /app/history/segments \
  --cutoff 2026-01-01T00:00:00+00:00 \
  --key-id generation-key-1 \
  --apply
```

The apply path:

1. takes the shared history lock;
2. verifies source identity, sidecar absence, SQLite integrity, and current schema;
3. writes and fsyncs a byte-identical v1 rollback snapshot;
4. writes the pending journal;
5. seals and authenticates the immutable segment before publication;
6. stages the complementary hot database using absolute-time comparisons;
7. updates the journal before replacing the hot database;
8. writes and fsyncs the complete catalog;
9. removes the pending journal last.

A committed row cannot silently disappear between segment and hot snapshots.
Normal history writes, store initialization, WAL setup, and restore replacement
all use the same lock domain.

## Recovery and rollback

Inspect first without `--apply`.

Interrupted migration recovery:

```bash
docker compose run --rm --entrypoint python enclosure-history scripts/migrate_segmented_history.py \
  --source /app/history/history.db \
  --segments-dir /app/history/segments \
  --recover-rollback
```

Apply the reported recovery:

```bash
docker compose run --rm --entrypoint python enclosure-history scripts/migrate_segmented_history.py \
  --source /app/history/history.db \
  --segments-dir /app/history/segments \
  --recover-rollback \
  --apply
```

Recovery is phase-bound. It restores or finalizes only when the live source
matches a digest allowed by the durable journal. A divergent live database is
preserved and recovery fails. A segment published immediately before a crash is
retired only when its filename, size, digest, inode, and one-link or two-link
publication state match the journal.

If rollback stops while publishing its marker, startup cancels an unstarted
rollback. Repeating the explicit rollback instead completes it. A catalog
still linked to its publisher's temporary name is verified against its sealed
segments before rollback reconciles the names. Unexpected links or files
stop rollback before the hot database is replaced.

Migration recovery retains displaced History files in `.migration-quarantine`
inside the segments directory. The receipt identifies the quarantine and the
publisher names reconciled during rollback. Allow room for the pre-rollback hot
database. Keep the quarantine until the recovered History has been verified;
it is not an active catalog or a substitute for a backup.

A crash before publication can leave a lone `.catalog-XXXXXXXX.json` or
`.migration-pending-XXXXXXXX.json`. Rollback lists recognized temporaries on
its dry run and moves them to quarantine on `--apply` without using their
contents. They must belong to the user running rollback. Markers must be `0600`;
for catalogs, `0600` is the initial mode and `0640` is the publication mode.

If rollback names a temporary with unexpected ownership or permissions (for
example, a marker from an older root-run container), leave the service and all
writers stopped. Record its name, ownership and links. Verify it is not the
active catalog, marker, or a linked peer. Only then have an administrator move
the named file intact to a private location outside the segments directory and
repeat the dry run. Do not delete it or change its permissions to pass the check.

### Leftover staging artifact

An unauthenticated staging error lists every unexpected
`.<hot-name>.segmented-*.sqlite3` and `.rotation-catalog-*.json` path. Migration
recovery and later-generation `--recover` also name every path for an
unreferenced `.segment-*.sqlite3` temporary artifact. Treat every reported path
as untrusted evidence. A matching filename does not prove that migration or
rotation created the file.

1. Stop or otherwise quiesce the history service and every history writer or
   maintenance job. Run `COMPOSE_PROFILES='*' docker compose down` for the deployment and
   stop any writers outside Compose separately.
2. Record the exact path and metadata for each reported file before changing
   anything.
3. Inspect the pending activation journal and active `catalog.json`. Prove that
   each reported file is not journal-referenced and not catalog-selected.
4. After that proof, remove only the named path. Do not remove a file based only
   on its name, age, SQLite contents, or JSON contents.
5. Rerun dry-run recovery without `--apply`. Review the result before applying
   recovery.

Never use wildcard deletion in the history directory. Keep the activation
journal and every other staging, rollback, hot, catalog, and segment artifact in
place unless its exact identity and recovery role have been verified.

Rollback a completed cataloged migration:

```bash
docker compose run --rm --entrypoint python enclosure-history scripts/migrate_segmented_history.py \
  --source /app/history/history.db \
  --segments-dir /app/history/segments \
  --rollback

docker compose run --rm --entrypoint python enclosure-history scripts/migrate_segmented_history.py \
  --source /app/history/history.db \
  --segments-dir /app/history/segments \
  --rollback \
  --apply
```

Rollback verifies the catalog, every segment digest, and the retained v1 digest
before replacing the hot database. It removes the activated cataloged segment
generation and retains the v1 rollback snapshot.

## Later-generation append recovery contract

The first later-generation transaction appends one immutable segment and
publishes one complete catalog generation. It does not delete or rewrite an
existing segment and does not create tombstones or `supersedes` entries.

The transaction owns these artifacts under one exclusive history lock:

| Artifact | Role |
|---|---|
| writable hot database | Active write target before and after the transaction. |
| prior-hot rollback copy | Exact authenticated bytes needed to reverse a pre-commit hot replacement. |
| immutable new segment | Newly sealed historical rows, published under a no-clobber generation name. |
| active `catalog.json` | Commit point that selects the complete readable generation. |
| prior-catalog rollback copy | Exact authenticated previous catalog retained until commit cleanup. |
| staged hot database | Complementary hot rows, built without mutating the active source. |
| staged candidate catalog | Complete prior segment list plus the new segment. |
| hot-adjacent activation journal | Private fsynced state that blocks readers and authenticates recovery. |

The hot database, segment directory, catalog, staging paths, rollback artifacts,
and journal must remain in the same validated directory mount and lock domain.
File bind mounts, symlinked parents, hard-link aliases, or mount aliases fail
before journal creation. The transaction also rejects SQLite `-wal`, `-shm`, and
`-journal` sidecars before copying any bytes. Recovery rejects hard-linked
journals and sidecars beside every immutable segment. Readers recheck both the
activation marker and immutable-segment sidecars on each use, including readers
created before rotation starts.

The activation journal is written at the path returned by
`activation_pending_path(hot_path)`. Existing readers already fail visibly while
that path exists. Before a phase can rely on an artifact, the journal records:

- journal version, operation, transaction ID, and current phase;
- prior and candidate generation IDs;
- canonical relative names for every staged, rollback, and final artifact;
- prior catalog SHA-256 and byte size;
- source hot SHA-256 and byte size;
- prior-hot rollback SHA-256 and byte size after the copy is closed;
- new segment ID, monotonic sequence, final name, SHA-256, byte size, coverage,
  row counts, sealed timestamp, and key ID;
- staged hot SHA-256 and byte size;
- candidate catalog SHA-256 and byte size after final serialization;
- scheduled FULL-backup artifact name, SHA-256, byte size, included-group proof,
  and successful timestamp.

Every journal update is private, atomically replaced, fsynced, and followed by a
parent-directory fsync. Recovery may remove, replace, or promote an artifact only
when its current regular-file bytes match the journal's exact name, size, and
SHA-256. Cleanup first moves the named file into a private quarantine and then
authenticates the moved inode. If the name changed, recovery restores the
replacement and fails closed instead of unlinking it. A file that merely parses
as SQLite or JSON is not authenticated.

### Durable phase state machine

These are all persisted rotation phases accepted by `ROTATION_JOURNAL_PHASES`
in `history_service/segment_rotation.py`. The state column describes the
checkpoint, not every possible crash state. Publication can change a live file
before the next journal update. Recovery authenticates the live catalog against
exactly one of the recorded prior and candidate identities, rather than choosing
from the phase name alone.

| Phase | Durable state | Recovery outcome |
|---|---|---|
| `prepared` | Initial journal, verified backup evidence, prior catalog and source identities, and both rollback copies are durable. A further journal write in this phase records the new segment's name, size, and digest before publication. | With the prior catalog active, keep the prior hot and catalog, then enter `prior-restored` before authenticated cleanup. A crash during segment publication can leave an authenticated orphan even in this phase. |
| `segment-published` | The new segment is published without clobbering an existing name and its directory is fsynced. Prior hot and catalog remain active. A further journal write records the staged hot before catalog staging. | With the prior catalog active, keep the prior hot and catalog, then enter `prior-restored` before removing authenticated staging artifacts and the new segment. |
| `hot-staged` | New segment is durable. Closed, hashed staged hot and candidate catalog bytes are recorded. Prior hot and catalog remain active at this checkpoint. | With the prior catalog active, keep the prior hot or restore it if hot replacement already occurred, then enter `prior-restored` before cleanup. |
| `hot-replaced` | Live hot matches the staged-hot digest; both rollback copies remain; active catalog is still prior at this checkpoint. | Restore the prior hot if the prior catalog remains active. If candidate catalog publication already occurred, authenticate and finalize the candidate instead. Persist the selected terminal phase before cleanup. |
| `catalog-replaced` | Live hot, new segment, and active catalog match the candidate generation; both rollback copies remain. | With the candidate catalog active, authenticate the candidate hot, new segment, and every catalog-selected segment, then enter `cleanup`. |
| `cleanup` | The terminal decision selects the candidate generation. Rollback or staging artifacts may already have been removed. | Revalidate the selected candidate generation, refresh the durable `cleanup` journal, and remove only remaining authenticated rollback and staging artifacts. Remove the journal last. |
| `prior-restored` | Recovery has verified the retained segments and authenticated the prior hot and catalog. Any needed hot restoration has completed its parent-directory fsync. The terminal journal selects the prior generation before cleanup. | Require the prior hot and catalog and revalidate every retained segment. Refresh the durable `prior-restored` journal, remove only remaining authenticated new-segment, staging, and rollback artifacts, and remove the journal last. |

For a nonterminal phase, both rollback copies must still exist and match their
journal records. If the live catalog matches the prior record, the hot database
must match either the prior source or the staged hot record. Recovery verifies
the prior catalog's retained segments and restores the prior hot when needed.
If the live catalog matches the candidate record, the hot database and new
segment must match their candidate records and every catalog-selected segment
must verify. A catalog matching neither record, or both, fails closed.

Only `cleanup` and `prior-restored` permit missing rollback copies as already
retired evidence. Every remaining rollback copy must still authenticate.
`cleanup` requires the candidate catalog and hot; `prior-restored` requires the
prior catalog and hot. Recovery never switches the selected generation on replay,
even if the other generation's recorded bytes reappear. This allowance does not
permit missing or divergent files in the selected generation. Recorded staging
paths already consumed or removed, and an already-removed orphan new segment on
the prior branch, need not be recreated. Any remaining artifact must pass its
own authentication before deletion.

On apply, recovery authenticates the current journal and writes the selected
terminal phase before removing cleanup evidence. It repeats that write on every
applied replay, including an already terminal phase. The journal file fsync and
parent-directory fsync must both finish before cleanup proceeds. Either fsync
failure stops cleanup, even if the journal replacement is already visible. After
a failure, keep the journal and remaining evidence for recovery. Cleanup fsyncs
the affected directories and removes the authenticated journal last. Readers
remain blocked while the activation journal exists.

The public recovery API holds the history write lock. `--recover` without
`--apply` reports `prior-generation-ready-to-restore` or
`candidate-ready-to-finalize` after the branch checks, even for a terminal phase;
these are not proof that cleanup has completed. An applied recovery reports
`prior-generation-restored` or `candidate-finalized` only after journal removal.
For these journal-backed receipts, `phase` is the phase read at entry, not the
terminal phase newly written during that call.

### Admission and accounting rules

- Verify the active catalog and every active segment through pinned descriptors.
- Require a recent scheduled FULL backup that selected a present `history_db` and
  whose current archive bytes match the status name, size, and SHA-256. After the
  first rotation, each later rotation requires a strictly newer backup artifact
  than the one recorded in the active catalog.
- Check temporary and final free-space headroom on each affected filesystem
  before copying. Repeat the check before publication if the filesystems differ.
- Observe the source identity and SQLite sidecar absence twice, with a bounded
  delay after preflight. Abort before rollback or journal creation when a writer
  changes the source or creates a sidecar between observations.
- Allocate monotonic `generation-NNNN`, `segment-NNNN`, and sequence values from
  the authenticated prior catalog. Refuse overflow, collisions, or gaps.
- Retain every prior active segment in the candidate catalog and append exactly
  one new segment. Refuse a 33rd active segment.
- Keep each segment at or below `1,610,612,736` bytes and keep the 5,000-row query
  limit.
- Validate offset-aware timestamps before publication and partition every
  historical row into exactly one of the new segment or complementary hot file.
  Operational cutoffs are snapped down to the containing UTC-day boundary so a
  rollup bucket cannot be split across generations.
- Assert exact row accounting per history table across prior segments, the new
  segment, and hot storage before catalog publication.

No source, catalog, segment, or rollback cleanup occurs when backup evidence,
headroom, path identity, timestamp validity, row accounting, fsync, or digest
verification fails.

The publisher's effective UID must be the hot database's stored owner, not
merely the configured history service UID. Base Compose runs history as `0:0`;
the prepared non-root overlay defaults to `10001:10001`. Neither tells you who
owns existing history. In particular, [dropping the non-root overlay](../wiki/Troubleshooting.md)
leaves app-owned history readable by a root-run service. A root publisher still
fails the hot-database owner check in that deployment.

After a fresh scheduled FULL backup succeeds, stop the history service cleanly
and verify that the one-shot backup container has exited. Confirm that
`backup-status/scheduled-backup.json` reports the successful run and that the
configured host destination is `backups/scheduled`, corresponding to
`/app/backups/scheduled`. Keep writers stopped through staging, dry run, apply,
and any recovery.

From the deployment directory, inspect metadata without following leaf symlinks.
These GNU `stat` arguments report names, types, numeric owners, modes, and link
counts, not database or credential contents:

```bash
stat -c '%n type=%F uid=%u gid=%g mode=%a links=%h' -- \
  history history/history.db history/segments \
  backups/scheduled backup-status backup-status/scheduled-backup.json
```

Use the actual bind source paths if the deployment overrides them. Inspect the
status-named archive's metadata separately. Do not substitute the service's
`user` value for these observations. Set the five shell inputs below explicitly:

- `HISTORY_UID` and `HISTORY_GID` are the stored hot-database owner and group.
  The existing history bind directory must have that same owner/group for this
  staging recipe. Existing segments must retain their documented ownership and
  modes. A mismatch is HOLD for owner investigation, not permission to chown.
- `BACKUP_UID` and `BACKUP_GID` are the observed scheduled-archive owner/group,
  which must agree with the backup worker identity and its private directory.
  Base backup defaults to `0:0`; the non-root overlay defaults to `1000:1000`.
  These are service defaults, not evidence of stored ownership.
- `APP_GID` is the configured positive shared-status group, default `10001`.
  Confirm it against the status directory/file group. Do not set `APP_GID=0`
  or assume it equals `HISTORY_GID`, even for root-owned history.

For example, an observed root-owned bind and hot database use `HISTORY_UID=0`
and `HISTORY_GID=0`. An observed `10001:10001` bind and database use
`HISTORY_UID=10001` and `HISTORY_GID=10001`, even after reverting the service to
root. Custom IDs require the corresponding observed values. Keep existing
ownership; do not recursively chown history or backups to make examples fit.
Reject symlinks, unexpected file types, or ambiguous mounts before continuing.
The staging block retains its descriptor, owner, mode, and link checks.

A separate backup UID owns private `0600` archives that a non-root history owner
cannot directly read. The staging block uses host permission to copy only the
verified status-named archive and assigns only that new copy and its staging
directory to the stored history owner. It does not change existing ownership.
These required inputs are helper values, not new Compose settings:

```bash
: "${HISTORY_UID:?Set the observed hot-database owner UID}"
: "${HISTORY_GID:?Set the observed hot-database group GID}"
: "${APP_GID:?Set the positive shared-status group GID}"
: "${BACKUP_UID:?Set the observed scheduled-backup owner UID}"
: "${BACKUP_GID:?Set the observed scheduled-backup group GID}"
sudo env HISTORY_UID="$HISTORY_UID" HISTORY_GID="$HISTORY_GID" APP_GID="$APP_GID" BACKUP_UID="$BACKUP_UID" BACKUP_GID="$BACKUP_GID" python3 - <<'PY'
import hashlib
import json
import os
import re
import stat

ARCHIVE_NAME = re.compile(
    r"jbod-scheduled-backup-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}"
    r"(?:\.7z|\.tar\.zst\.enc)\Z"
)
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
CLOEXEC = getattr(os, "O_CLOEXEC", 0)
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | NOFOLLOW | CLOEXEC
READ_FLAGS = os.O_RDONLY | NOFOLLOW | CLOEXEC
STAGE_NAME = ".segment-rotation-backup"


def numeric_id(name):
    raw = os.environ.get(name, "")
    if not raw.isdecimal():
        raise SystemExit(f"{name} must be a numeric ID")
    value = int(raw)
    if name == "APP_GID" and value == 0:
        raise SystemExit("APP_GID must be a positive shared-status group ID")
    return value


def read_regular(directory_fd, name, limit):
    descriptor = os.open(name, READ_FLAGS, dir_fd=directory_fd)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise SystemExit("required evidence is not a single regular file")
        chunks = []
        remaining = limit + 1
        while remaining:
            chunk = os.read(descriptor, min(1024 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        content = b"".join(chunks)
        if len(content) > limit or os.read(descriptor, 1):
            raise SystemExit("required evidence exceeds its staging limit")
        return content, metadata
    finally:
        os.close(descriptor)


def hash_descriptor(descriptor):
    os.lseek(descriptor, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    size = 0
    while True:
        chunk = os.read(descriptor, 1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
        size += len(chunk)
    return size, digest.hexdigest()


history_uid = numeric_id("HISTORY_UID")
history_gid = numeric_id("HISTORY_GID")
status_gid = numeric_id("APP_GID")
backup_uid = numeric_id("BACKUP_UID")
backup_gid = numeric_id("BACKUP_GID")
status_directory = os.open("backup-status", DIRECTORY_FLAGS)
backup_root = os.open("backups", DIRECTORY_FLAGS)
backup_directory = os.open("scheduled", DIRECTORY_FLAGS, dir_fd=backup_root)
history_directory = os.open("history", DIRECTORY_FLAGS)
stage_directory = None
stage_created = False
source = None
staged_name = None
try:
    backup_metadata = os.fstat(backup_directory)
    history_metadata = os.fstat(history_directory)
    if (
        stat.S_IMODE(backup_metadata.st_mode) != 0o700
        or (backup_metadata.st_uid, backup_metadata.st_gid) != (backup_uid, backup_gid)
    ):
        raise SystemExit("scheduled backup directory ownership or mode is invalid")
    if (history_metadata.st_uid, history_metadata.st_gid) != (history_uid, history_gid):
        raise SystemExit("history directory ownership is invalid")

    status_bytes, status_metadata = read_regular(
        status_directory, "scheduled-backup.json", 64 * 1024
    )
    if (
        stat.S_IMODE(status_metadata.st_mode) != 0o640
        or (status_metadata.st_uid, status_metadata.st_gid) != (backup_uid, status_gid)
    ):
        raise SystemExit("scheduled backup status ownership or mode is invalid")
    try:
        status_payload = json.loads(status_bytes)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise SystemExit("scheduled backup status is invalid") from error
    if not isinstance(status_payload, dict):
        raise SystemExit("scheduled backup status is invalid")
    artifact_name = status_payload.get("last_artifact_name")
    expected_size = status_payload.get("last_size_bytes")
    expected_digest = status_payload.get("last_sha256")
    included_groups = status_payload.get("included_groups")
    absent_groups = status_payload.get("last_absent_groups")
    if (
        status_payload.get("enabled") is not True
        or type(status_payload.get("success_count")) is not int
        or status_payload["success_count"] <= 0
        or status_payload.get("last_error_code") is not None
        or not isinstance(included_groups, list)
        or "history_db" not in included_groups
        or not isinstance(absent_groups, list)
        or "history_db" in absent_groups
        or not isinstance(artifact_name, str)
        or ARCHIVE_NAME.fullmatch(artifact_name) is None
        or type(expected_size) is not int
        or expected_size <= 0
        or not isinstance(expected_digest, str)
        or re.fullmatch(r"[0-9a-f]{64}", expected_digest) is None
    ):
        raise SystemExit("scheduled backup status lacks complete FULL backup evidence")

    source = os.open(artifact_name, READ_FLAGS, dir_fd=backup_directory)
    source_before = os.fstat(source)
    if (
        not stat.S_ISREG(source_before.st_mode)
        or source_before.st_nlink != 1
        or stat.S_IMODE(source_before.st_mode) != 0o600
        or (source_before.st_uid, source_before.st_gid) != (backup_uid, backup_gid)
    ):
        raise SystemExit("scheduled backup archive ownership or mode is invalid")
    verified_size, verified_digest = hash_descriptor(source)
    source_verified = os.fstat(source)
    if (
        (source_before.st_dev, source_before.st_ino, source_before.st_size, source_before.st_mtime_ns)
        != (source_verified.st_dev, source_verified.st_ino, source_verified.st_size, source_verified.st_mtime_ns)
        or verified_size != expected_size
        or verified_digest != expected_digest
    ):
        raise SystemExit("scheduled backup archive failed integrity verification")
    os.lseek(source, 0, os.SEEK_SET)

    os.mkdir(STAGE_NAME, 0o700, dir_fd=history_directory)
    stage_created = True
    stage_directory = os.open(STAGE_NAME, DIRECTORY_FLAGS, dir_fd=history_directory)
    os.fchown(stage_directory, history_uid, history_gid)
    os.fchmod(stage_directory, 0o700)
    destination = os.open(
        artifact_name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW | CLOEXEC,
        0o600,
        dir_fd=stage_directory,
    )
    staged_name = artifact_name
    copied_size = 0
    copied_digest = hashlib.sha256()
    try:
        while True:
            chunk = os.read(source, 1024 * 1024)
            if not chunk:
                break
            copied_digest.update(chunk)
            copied_size += len(chunk)
            view = memoryview(chunk)
            while view:
                view = view[os.write(destination, view):]
        os.fsync(destination)
        os.fchown(destination, history_uid, history_gid)
        os.fchmod(destination, 0o600)
        staged_metadata = os.fstat(destination)
    finally:
        os.close(destination)

    source_after = os.fstat(source)
    if (
        (source_before.st_dev, source_before.st_ino, source_before.st_size, source_before.st_mtime_ns)
        != (source_after.st_dev, source_after.st_ino, source_after.st_size, source_after.st_mtime_ns)
        or copied_size != expected_size
        or copied_digest.hexdigest() != expected_digest
        or staged_metadata.st_size != expected_size
        or stat.S_IMODE(staged_metadata.st_mode) != 0o600
        or (staged_metadata.st_uid, staged_metadata.st_gid) != (history_uid, history_gid)
    ):
        raise SystemExit("scheduled backup archive changed or failed integrity verification")
    current_status, _ = read_regular(status_directory, "scheduled-backup.json", 64 * 1024)
    if current_status != status_bytes or os.listdir(stage_directory) != [artifact_name]:
        raise SystemExit("scheduled backup status changed or staging is not bounded")
    os.fsync(stage_directory)
    os.fsync(history_directory)
except BaseException:
    if stage_directory is not None and staged_name is not None:
        os.unlink(staged_name, dir_fd=stage_directory)
    if stage_directory is not None:
        os.close(stage_directory)
        stage_directory = None
    if stage_created:
        os.rmdir(STAGE_NAME, dir_fd=history_directory)
    raise
finally:
    if source is not None:
        os.close(source)
    if stage_directory is not None:
        os.close(stage_directory)
    os.close(history_directory)
    os.close(backup_directory)
    os.close(backup_root)
    os.close(status_directory)
print("staged_backup=ok")
PY
```

The staging block refuses an existing staging directory, unsafe names, symlinks,
hard links, wrong owners or modes, incomplete FULL-backup status, source changes,
or a size/SHA-256 mismatch. It does not read or copy the passphrase and prints no
artifact name or digest. The rotation dry run performs the canonical status and
freshness validation again. Staging alone does not authorize publication:
stale status must still fail the rotation dry run and apply admission.

Dry-run the next append transaction while the history service remains quiesced.
Each command explicitly selects the stored `HISTORY_UID:HISTORY_GID` for this
one-shot publisher. `--no-deps` prevents Compose from starting dependencies.
This does not change the long-running service identity. Keep the same inspected
values from staging for dry run, apply, and recovery.

Before running, check the complete ordered Compose configuration. The publisher
must use the same directory bind at `/app/history`, a writable history mount,
and the existing read-only `/app/backup-status` mount. Its effective UID must
match the hot owner; its primary GID must be the stored history GID so newly
published files retain that group. A non-root publisher also needs status read
and directory-traverse access through `APP_GID`, either as its primary GID or
an already configured supplementary group. `--user` does not add supplementary
groups. The base and non-root history services do not declare `group_add`.
For ordinary app-owned history, `HISTORY_GID=APP_GID` supplies that access.
Do not assume UID 0 bypasses permissions when the active overlay drops its
capabilities. If the existing runtime cannot supply the required identity,
groups, mounts, and access, HOLD for an owner-approved runtime configuration.
Do not relax archive modes or path/link checks, add privileges, or migrate
ownership as a workaround.

The commands below show the base chain. For a prepared non-root deployment,
use `docker compose -f docker-compose.yml -f docker-compose.nonroot.yml` in
place of `docker compose` in every command below. Retain all other ordered
files and runtime settings used by that deployment. A reverted root-run service
with app-owned history still uses that stored owner's `--user` override.
Actual root/separate-UID staging and container-runtime qualification remain
open in [#736](https://github.com/gcs8/truenas-jbod-ui/issues/736); source and
synthetic command checks do not qualify a deployment.

```bash
docker compose run --rm --no-deps --user "${HISTORY_UID:?}:${HISTORY_GID:?}" --entrypoint python enclosure-history scripts/rotate_segmented_history.py \
  --source /app/history/history.db \
  --segments-dir /app/history/segments \
  --cutoff 2026-08-01T00:00:00+00:00 \
  --key-id generation-key-2 \
  --scheduled-backup-dir /app/history/.segment-rotation-backup \
  --scheduled-backup-status /app/backup-status/scheduled-backup.json
```

Dry-run validates the current directory mode but does not change it or create
transaction artifacts.

Apply only after the dry run succeeds and the history service remains quiesced:

```bash
docker compose run --rm --no-deps --user "${HISTORY_UID:?}:${HISTORY_GID:?}" --entrypoint python enclosure-history scripts/rotate_segmented_history.py \
  --source /app/history/history.db \
  --segments-dir /app/history/segments \
  --cutoff 2026-08-01T00:00:00+00:00 \
  --key-id generation-key-2 \
  --scheduled-backup-dir /app/history/.segment-rotation-backup \
  --scheduled-backup-status /app/backup-status/scheduled-backup.json \
  --apply
```

Inspect a pending recovery without changing files, then repeat with `--apply`
only after reviewing the reported phase:

```bash
docker compose run --rm --no-deps --user "${HISTORY_UID:?}:${HISTORY_GID:?}" --entrypoint python enclosure-history scripts/rotate_segmented_history.py \
  --source /app/history/history.db \
  --segments-dir /app/history/segments \
  --recover
```

After reviewing the rotation result and preserving any required failure
evidence, remove only the fixed staging directory. Do not broaden this path:

```bash
sudo rm -rf --one-file-system -- history/.segment-rotation-backup
```

These commands define an offline operator path. They do not authorize a
production rotation or remove the release gates below.

## Query behavior

All route-level history reads use the segmented reader when a catalog is
configured:

- slot events;
- raw, hourly, and daily metric samples;
- disk-followed metrics and disk homes;
- slot history bundles;
- batched multi-slot scope history;
- global counts, current-scope activity, historical system summaries, and
  total history storage size.

Multi-slot scope reads open each selected database once. Segment files are
opened with no-follow semantics, hashed through a pinned descriptor, and opened
by SQLite through that same descriptor. If a legacy split left partial rollups
for one logical bucket in both hot and sealed history, readers merge the rows by
bucket identity, sum counts and values, preserve extrema, and select the latest
counter value instead of returning duplicate points.

## Backup schema 2

A segmented full backup contains:

- the hot member at `history/history.sqlite3`;
- each immutable segment at `history/segments/<segment-id>.sqlite3`;
- generation metadata;
- a complete history catalog with segment sizes, SHA-256 digests, coverage,
  row counts, tombstones, and `supersedes` declarations.

Export pins and verifies the catalog and captures the hot snapshot while holding
the history write lock, then releases that lock before copying immutable segment
bytes. Every copied segment is checked against the pinned catalog digest and size
before packaging.

Import validates the manifest before payload extraction, checks every member
size and digest, validates every SQLite member, constructs a local catalog, and
stages the hot file and complete segment directory. Both adjacent candidates are
closed, fsynced, and recorded with exact names, sizes, SHA-256 values,
device/inode identities, modes, and ownership before the durable hot-adjacent
activation marker is published. Post-marker activation reauthenticates the live
prior and staged candidate immediately before rename, rejects any SQLite sidecar,
uses rename-only publication, and retains exact prior-file and prior-tree records.
Segmented reads reject while the marker exists, and so does every history store
connection, read or write, so no collector pass or API read can rewrite the hot
database header before recovery has compared it with the journal.

Recovery authenticates every live, staged, and previous artifact before acting.
It restores the complete prior generation when publication stopped before both
candidate targets became live. It finalizes forward only when the live hot file,
complete segment tree, catalog digests, and catalog generation ID all match the
journal. A divergent artifact or replaced marker is preserved and recovery fails
closed, with one exception: a live hot file or segment tree that is neither
generation, while the complete prior generation is still there. The import
itself (when the comparison after the rename fails) and recovery (when the
process ended first) then rename that live copy to
`.<name>.mismatch-<transaction>` beside it and restore the prior generation.
The prior copies are checked first. Nothing in the app removes the mismatching
copy; the log or the recovery receipt (`mismatched_copies`) names it. An import
that had already recorded its `commit` decision still fails closed. Ordinary commit cleanup applies the same identity-bound authentication to
the live candidate and parked prior generation. The shared history lock and marker
remain held through commit cleanup or rollback cleanup, and the marker is removed
last.

When the same import also restores configuration files or folders (config,
runtime overrides, profiles, mappings, aliases, slot cache, SSH keys, TLS trust or
known hosts), the marker becomes a whole-import journal (version 2). Before
anything is staged in a configuration folder, the import writes a private record
there, `.truenas-jbod-ui-import-seal-<transaction>`. Before each target changes,
the import rewrites its folder's record (write, fsync, rename, folder fsync) to
add the target's absolute path, the identity of its folder, its fixed staging
and prior names, and the exact prior and candidate records. The first folder's
record also lists every folder before anything in that folder changes, and holds
the decision: `pending`, then `commit` before commit cleanup or `rollback` before
an in-process rollback. It also keeps the journal's prior and candidate records
of the history database and the segments folder, with their paths, written
before anything is staged. The journal lives in the
history folder, which lower-trust services can write, so it is only an index:
it names the transaction
and the first folder, and repeats each target and the history records for a
cross-check. Recovery acts
only on targets the folder records list, converges every folder the first record
lists, and takes the decision from that record, never from the journal: `commit`
finishes forward, and `pending` or `rollback` returns every target and the
history to the prior generation. Parked prior and displaced configuration copies
are retired by an authenticated rename before they are deleted, so a crash
part-way through a delete never leaves a recorded path half removed. With the
journal the restore wrote, recovery reports `prior-generation-restored` or
`candidate-finalized` only after history and every target the folder records
list agree, then removes the journal and the folder records. Before it changes
anything, recovery also lists, by name only, the configuration folders that the
application's own settings name: the folders of the files and folders above, for
the configured layout, the default layout and the legacy container layout, never
a folder named on the history volume. If one of them holds a restore record this
recovery does not settle (the journal was removed, broken, rewritten as a
history-only journal or replaced by one that does not name that record, the
record belongs to another restore, or a crash came after the journal was removed
and before the records were), recovery changes nothing and returns
`configuration-recovery-incomplete` with the folders that hold such records
under `folders`. A folder that exists but cannot be listed is reported under
`unreadable_folders` as not read, never as holding records: make it readable
and searchable by the user that runs recovery and run recovery again. Every
folder recovery lists while it holds the history lock (these settings folders,
the history folder and the segments folder) is listed with a bound of 1,000,000
entries and 1,000 names that match what recovery looks for; past either bound
recovery changes nothing and returns `recovery-scan-limit-reached` with the
folder's role and the counts. Lists of unsettled configuration folders and
unreferenced segment temporaries show at most ten printable names and give the total.

Recovery also checks private retirement folders. With the configuration record
and journal present, it removes only a discarded staged or prior copy whose
remaining files and directories still match that transaction's records. Missing
descendants are expected after an interrupted deletion. Before deleting a discarded
copy, reclaim gives its private folder a name tied to the transaction and the
folder's identity. If reclaim stops after deleting the copy, a retry can remove
that same empty folder. Other empty folders, unexpected children and changed
copies are left alone. The dry run lists folder names under `would_reclaim`;
`--apply` lists those it removed under `reclaimed`.

Compare paths under `retired_remainders` with the restore records and a verified
backup before manually removing anything. Even if the generation was restored
or finalized, `--apply` exits 3 if this list is nonempty. Without the records,
recovery names the remainders but changes nothing. An empty or torn activation
journal also gets an incomplete receipt; keep the journal and verify both
generations. The command exits 3 for incomplete recovery or a scan-limit receipt,
0 for other printed receipts and 1 for a refusal. SQLite temporary-file
maintenance runs only after a successful `--apply`.
Records left after the journal is gone are cleaned up as described in "Clean up
restore records left after an interrupted restore" below. It refuses,
changes nothing and keeps the journal with a named `reason`
when the journal is malformed or overlaps history (`journal-invalid`), was
written by another user (`journal-owner-mismatch`), a folder is missing or is
not the one the restore used (`configuration-target-unavailable`), a folder
record is missing, malformed or does not belong to the first folder's record
(`configuration-target-unsealed`), the journal names a target that its folder's
record does not list exactly (`configuration-target-unrecorded`), the
journal's history records are not exactly the ones the first folder's record
holds, the history paths recovery was given are not the recorded ones (a
symbolic link above the history folder is followed before the comparison; the
folder's own name and the names inside it must be the recorded ones), or that
record holds none (`history-target-unrecorded`), a recorded
file changed (`configuration-target-divergent`), the prior copy is gone
(`prior-generation-unavailable`), or a committed import no longer holds the
candidate (`committed-generation-incomplete`). Builds that only know version 1
refuse a version 2 journal rather than recovering history alone (#1196).

What this protects: recovery deletes, replaces or renames a configuration path
only when the record in that path's own folder, written by the restore before
the path changed, names it, and it moves the listed targets together to their
recorded prior or candidate as the restore's recorded decision says. Editing
the journal cannot change that. A writer of the history folder can still delete,
break or rewrite the journal so that recovery leaves configuration as the
interrupted import left it; recovery then reports
`configuration-recovery-incomplete` instead of success, as long as the records
are in a folder the settings name and recovery runs where that folder is
mounted. Such a writer can also make recovery refuse. The history records
recovery acts on are the ones the first folder's record holds, so editing them
in the journal cannot choose which history recovery keeps: recovery refuses
with `history-target-unrecorded` before it changes anything, on either volume.
Recovery reports success only when the history database and the segments
folder match, by content, the copy those records give for the recorded
decision. Such a writer can still delete or change the history files
themselves, so that recovery refuses and history cannot return to the side the
decision selects, and can change history after recovery finishes. A writer of a configuration folder can change those files
directly; recovery gives it no more than that.

Limits: a configuration destination outside the folders the settings name is not
checked, and a recovery run where the configuration folders are not mounted
(the history container) cannot see their records. Only a recovery run with
`APP_SERVICE_ROLE=admin` prints a receipt that reads as if the folders were
checked. With the role `history`, unset (as in a Compose file from before the
roles existed), blank or anything else, the receipt carries
`configuration_folders_checked: false` and a message that says the folders were
not checked there and gives the admin-service command that checks them; the
history service's startup message for a pending activation names the same
command. The role changes only this label, not what recovery reads or changes. When an interrupted import may have restored configuration, run
recovery through the admin service as described below.

The history container does not mount the configuration volume, and in the base
Compose file the admin service that ran the restore writes the journal as root.
Recovery from the history container therefore refuses such a journal with
`journal-owner-mismatch` or `configuration-target-unavailable`. Run the same
`scripts/rotate_segmented_history.py --source ... --segments-dir ... --recover`
arguments shown in the rotation section above through the admin service instead:
`docker compose run --rm --no-deps -e APP_SERVICE_ROLE=admin
--entrypoint python enclosure-admin` with no `--user` override, since that
service mounts configuration, data and history as the identity that ran the
restore. The command sets the role itself, so it gives the checked receipt on
an installation that kept an older Compose file with no role entries. Add
`--apply` only after reviewing the reported state. A history-only restore keeps
the version 1 journal and the history-container command unchanged; only a
recovery run through the admin service also checks the configuration folders.
Use the admin service also for a history-only restore that Admin or the main
page still calls interrupted: only it can remove the note next to `config.yaml`
(#1967).

In Admin, **Finish or undo** in the interrupted-restore notice runs this recovery
with the same checks and lock (#2106). It can also undo a restore that is fully
in place, which the command does not: every earlier copy must still match its
record and the earlier history must open. The first folder's record is changed
from `commit` to `rollback` before the first file moves, so a repeated recovery
goes the same way.

Clean up restore records left after an interrupted restore. A crash after the
restore, or its recovery, removed the journal and before it removed the folder
records leaves configuration and history in one generation and the records in
place. Restoring the same backup again in Admin settles this case, and Admin says
so while its note is there. Without the note, or to avoid another restore, use
the steps below. Recovery then reports `configuration-recovery-incomplete` on every run
and changes nothing, because without the journal it cannot tell these records
from ones an edited journal left behind. To settle that case by hand:

1. Stop the whole project: `COMPOSE_PROFILES='*' docker compose down`. Keep it down until step 6.
2. Run the recovery dry run through the admin service (the command above,
   without `--apply`). It must exit with status 3, report
   `configuration-recovery-incomplete` and list folders under `folders`. If it
   reports anything else, or lists `unreadable_folders`, resolve that first;
   this procedure does not apply.
3. Confirm that no journal remains: `./history/.history.db.segmented-activation-pending.json`
   must not exist. If it exists, the restore is still pending: remove nothing
   and recover it with the journal.
4. Save the check below as `check-restore-records.py` and run it through the
   admin service, which takes the folders from the application's settings:
   `docker compose run --rm --no-deps -T --entrypoint python
   enclosure-admin - < check-restore-records.py`. It reads only. For each restore
   transaction it prints the decision held by the first folder's record and,
   for the history database, the segments folder and every file the records
   list, whether it holds the prior copy, the restored copy (`candidate`) or
   neither.
5. If it prints `STALE`, configuration and history both hold the generation
   that decision selects (`commit`: the restored copies; `pending` or
   `rollback`: the prior copies), so the restore or its recovery had finished.
   Remove exactly the files it prints after `remove`, in that order; the first
   folder's record comes last because it names the others. If it prints
   `KEEP`, remove nothing yet: a listed file or the history holds the other
   copy or neither, a record cannot be read, the first folder's record is
   missing or does not name the history, or a journal exists.
6. Run the dry run again. With no record left it ends with
   `Segment rotation recovery is not pending.` and status 1, the normal answer
   when nothing is pending. Then start the services; the history service no
   longer reports a pending activation.

The check compares the history database and the segments folder with the prior
and restored copies that the first folder's record names, so it does not call
records stale while configuration and history hold different generations, and
it never calls them stale while a journal exists. It compares the history
database byte for byte: once the history service has written to it, the check
cannot tell which generation it holds and prints `KEEP`, so run it before the
services start again. If it prints `KEEP` and no journal exists, nothing on the
two volumes says which generation is whole. The way out is to restore a known
good backup that carries both history and configuration, then remove the old
transaction's `.truenas-jbod-ui-import-seal-<transaction>` records from the
folders the dry run lists, the first folder's record (the one with `decision`)
last, and continue with step 6.

Lines starting `leftover` name a staging or prior copy beside a listed file
(`.<name>.restore-<transaction>` or `.<name>.previous-<transaction>`); a crash
just before a record listed such a copy can leave one, and a crash during a
record update can leave an unreadable `<record>.next-<transaction>`. Neither is
live configuration. A recovery that runs through the admin service removes the
ones the interrupted-restore note there belongs to (#1967); remove any others by
hand after step 6.

```python
# check-restore-records: list the restore records left in the configuration
# folders and say whether they are stale. It reads only; it changes nothing.
import json
import os
from pathlib import Path

from history_service.segment_catalog import activation_pending_path
from history_service.segmented_restore import file_matches, tree_matches
from history_service.system_backup import restore_configuration_folders

PREFIX = ".truenas-jbod-ui-import-seal-"
journal = activation_pending_path(os.environ.get("HISTORY_SQLITE_PATH", "/app/history/history.db"))


def holds(entry):
    """Whether a recorded path holds its prior copy, its candidate or neither."""
    path = Path(entry["path"])
    match = file_matches if entry["kind"] == "file" else tree_matches
    prior = entry["prior"]
    if match(path, entry["candidate"]):
        return "candidate"
    if match(path, prior) or (prior.get("kind") == "missing" and not os.path.lexists(path)):
        return "prior"
    return "neither"


transactions = {}
for folder in restore_configuration_folders():
    if folder.is_dir():
        for path in sorted(folder.iterdir()):
            if path.name.startswith(PREFIX):
                transaction = path.name[len(PREFIX):].split(".next-", 1)[0]
                transactions.setdefault(transaction, []).append(path)
if not transactions:
    print("No restore records found.")
for transaction, paths in sorted(transactions.items()):
    records, updates, problems = {}, [], []
    for path in paths:
        if ".next-" in path.name:
            updates.append(path)
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict) or not isinstance(payload.get("targets"), list):
                raise ValueError(path)
            records[path] = payload
        except (OSError, ValueError):
            problems.append(f"record {path} cannot be read")
    anchors = [path for path, payload in records.items() if payload.get("anchor") == payload.get("folder")]
    anchor = records[anchors[0]] if len(anchors) == 1 else {}
    decision = anchor.get("decision")
    print(f"transaction {transaction} decision {decision}")
    expected = "candidate" if decision == "commit" else "prior"
    if journal.exists():
        problems.append(f"the journal {journal} exists")
    if decision is None:
        problems.append("the first folder's record is missing or cannot be read")
    history = anchor.get("history")
    if not isinstance(history, list) or not history:
        problems.append("the first folder's record does not name the history")
        history = []
    checked = [("history", entry) for entry in history]
    checked += [("target", entry) for payload in records.values() for entry in payload["targets"]]
    for label, entry in checked:
        try:
            state = holds(entry)
            print(f"{label} {entry['path']} holds {state}")
            if state != expected:
                problems.append(f"{label} {entry['path']} does not hold the {expected} copy")
            for name in (entry.get("staged_name"), entry.get("previous_name")):
                if name and os.path.lexists(Path(entry["path"]).parent / name):
                    print(f"leftover {Path(entry['path']).parent / name}")
        except (KeyError, TypeError, AttributeError):
            problems.append(f"a record lists a {label} it does not describe")
    if problems:
        print("KEEP: " + "; ".join(problems))
        continue
    print("STALE: configuration and history hold the generation the decision selects")
    for path in [*updates, *[path for path in records if path not in anchors], *anchors]:
        print(f"remove {path}")
```

Schema 1 imports remain supported for hot-only deployments. Schema 2 import
requires `HISTORY_SEGMENT_CATALOG_PATH` on the target. Multi-gigabyte schema 2
FULL backups use the encrypted `tar.zst` stream format (TJBENC02) by default,
or encrypted portable 7z when `BACKUP_FULL_ARCHIVE_FORMAT=7z`, and the
file-backed admin/scheduled paths. The byte-returning compatibility APIs remain capped at 256 MiB; the
file-backed FULL paths have no fixed ceiling on the hot DB, sealed segments, or archive.
To set a ceiling, use `BACKUP_MAX_BYTES` (positive bytes; blank by default). It limits
the packed archive and the sum of its payload sizes separately. Disk space, compression
ratio, metadata parser limits and manifest integrity checks still apply. Legacy native scheduled AES-256-GCM envelopes remain readable within
the compatibility byte cap. Locked secret groups require encrypted portable
7z.

## Sharing backup status with the UI and History

In Compose, Kubernetes or another deployment, give the backup writer a
writable status directory. Mount the same directory read-only in the UI
and History. Compose uses `./backup-status` at `/app/backup-status`. Each
reader needs permission to read the files and traverse the directory.
Mount the directory so readers see files replaced by the writer.

The scheduler writes `BACKUP_ARCHIVE_STATUS_FILE` (default
`/app/backup-status/backup-archive.json`). The UI reads this for archive
and offsite copy failures. Set the same path in the UI. To require the
default path, pass the scheduler's `BACKUP_SCHEDULER_SOCKET` setting to
the UI. The UI needs no socket mount. A nondefault archive path also
opts in. The default path and the backup enable flags alone do not require
a report. A new config-only installation may have no report until the
first settings change.

Set `SCHEDULED_BACKUP_STATUS_FILE` on the FULL backup writer, UI and History
to share the scheduled run counts, age and retention evidence described
below. When this path is set, the UI reports the scheduled status as
unavailable until the first scheduled FULL run writes it. This file and
the archive report serve different purposes. When both are configured,
the UI expects both.

If an expected file is missing, unreadable or invalid, UI `/healthz`
reports `Backup status unavailable` as a degraded condition (HTTP 200).
With metrics enabled, UI `/metrics` exposes
`truenas_jbod_ui_backup_status_available` as 0 until all expected files
are readable, then 1. A 1 says nothing about the success or age of the
backup. The gauge is absent when neither file is required.

## Retention

The writable hot database continues to receive collector writes. Existing raw,
event, hourly, and daily retention settings apply to hot data. Immutable
segments are not edited by retention. Segment compaction or deletion requires a
new complete generation with validated tombstones and `supersedes` metadata.

In segmented mode, the collector does not call the legacy single-SQLite backup.
Before it removes or rolls up hot rows, it requires the durable scheduled-backup
status to prove a recent successful encrypted FULL backup that selected
`history_db`. Configure both values in `.env`:

```dotenv
SCHEDULED_BACKUP_STATUS_FILE=/app/backup-status/scheduled-backup.json
HISTORY_SEGMENTED_BACKUP_MAX_AGE_SECONDS=129600
```

The Compose history service mounts `backup-status` read-only. For the non-root
overlay, set `APP_GID` to the numeric application group and prepare that host
directory as the backup UID and that app GID with exact mode `2750`. The
one-shot backup writer publishes status as `0640`, verifies that the directory
and inherited file group equal the configured app GID, and refuses any other
directory mode or ownership. The status file must be a regular, non-symlink
file no larger than 64 KiB and must not be group-writable or world-writable. A
successful record requires a positive success count, archive size, digest, and
owned artifact name. Missing, unreadable, malformed, artifact-incomplete,
stale, failed, or history-excluding status blocks retention. A status that
selected `history_db` but reports it in `last_absent_groups` also blocks
retention.

The hot database persists each backup authorization as `ready`, `claimed`, or
`consumed`. A successful bounded pass with `has_more` returns the authorization
to `ready`; a failed pass is also retryable. A completed pass consumes it. A
process crash leaves the claim fail-closed so the next pass requires a newer
successful FULL backup. This durable state prevents a service restart from
reusing an already consumed backup. One non-blocking history write lock covers the
claim, every destructive retention batch, and the completion or release
transition. Rotation and restore therefore cannot replace the generation between
authorization and deletion.

Do not delete old segment files by hand. Do not edit `catalog.json` in place.

## Release gates

A release that enables segmented history must complete all of these gates:

1. full Python 3.12 and 3.14 suites, Ruff, compile, Node, Docker, and browser
   validation;
2. sabotage tests for marker, symlink, digest, lock, archive, and activation
   failures;
3. exact-byte independent candidate review;
4. encrypted export, mutation, import, and query drill on data larger than the
   current production history database;
5. development stack shutdown and cleanup after the drill;
6. a fresh verified production FULL backup from Admin;
7. immutable image digest verification before the one production deployment.

Production remains on the predecessor release until every gate passes.
