# Troubleshooting

This page is the short list of the failures you are most likely to hit.

Run these commands from the folder where your `compose.yaml` and `.env` live.
If Docker is on another machine, replace `localhost` with that host name or IP.

## Start here

Check that the containers are actually running:

```bash
docker compose ps
```

Check the main UI health paths:

```bash
curl http://localhost:8080/livez
curl http://localhost:8080/healthz
```

Follow recent logs:

```bash
docker compose logs --tail=150 -f
```

If `livez` is not `ok`, fix the container/runtime problem first. Then read the
`status`, `summary` and `problems` fields of `healthz`:

| `status` | HTTP | Meaning |
| --- | --- | --- |
| `ok` | 200 | Nothing to act on. Before the first inventory the summary says `Waiting for the first inventory`. |
| `degraded` | 200 | The TrueNAS API is unreachable or partial, SSH or the BMC failed, the history service is unavailable or degraded, or the UI cannot save new host keys automatically. The app keeps serving what it has. |
| `down` | 503 | A local fault the container cannot work through: it cannot write data or logs, read a configured known-hosts file, or create one in a missing or unwritable folder. See [Saves fail and the history service keeps restarting](#saves-fail-and-the-history-service-keeps-restarting). |

A remote system being down never makes `healthz` return 503. The UI re-checks
its folders at most every 30 seconds, so after a `chown` on the Docker host the
status returns to `ok` without a restart. The history service `/healthz` uses
the same words: `down` (HTTP 503) when its database could not be opened,
`degraded` (HTTP 200) for collection or cleanup failures.

## A container keeps restarting

`docker compose up -d` reports success even when a container fails as soon as
it starts. Check:

```bash
docker compose ps
docker compose logs --tail=50 enclosure-ui
```

A container that shows `Restarting` in `docker compose ps` has a startup
error. Read the last line of its log: it names the setting or folder that
stopped it. Use `enclosure-history` or `enclosure-admin` in place of
`enclosure-ui` for the other services. The admin container does not restart
on its own; it shows `Exited` instead.

## The app starts but the UI looks empty

Common causes:

- the `.env` host, API key, or credentials are wrong
- the Docker host cannot reach the TrueNAS host
- the selected system has no discovered enclosure yet
- the app is waiting on a slow first inventory pass

Good next steps:

- check the status chips near the top of the UI
- confirm the selected system in the header
- run `docker compose logs --tail=150 enclosure-ui`
- open `http://your-docker-host:8080/healthz`

## The app is up but slot mapping looks wrong

Common causes:

- SSH enrichment is off
- SES access is missing
- the wrong profile is selected
- a system needs explicit `enclosure_profiles`
- a generic Linux host needs `slot_hints`

Good next steps:

- check the warning banner
- confirm the selected system and enclosure
- inspect `config/config.yaml`
- confirm the SSH user can run the exact inventory commands shown in the admin
  setup page

### A saved assignment disagrees with the bay

If a disk appears twice, a bay that clearly reports a different disk shown nowhere else can show that disk instead. Otherwise the picture stays the same. The summary says so when a disk is shown more than once, or when a bay reports a disk that isn't shown. The warning names the saved disk. **Identify** still lights the bay. Check the serial at the chassis before pulling a disk. **Remove assignment** clears the saved choice. Editing the note does not confirm it.

### BMC bays are unknown

For fixed bays on a BMC-only system, choose **New system** in Admin. Add the
same server under an unused ID, select the layout and confirm the first BMC
bay number. Check a known bay with its locate light. If wrong, start again
with another new ID. Compare, then remove the old entry. Both entries poll the
BMC, so refresh one at a time. Notes and bay History stay with the old ID.

On `ipmi` systems, and on ESXi layouts that use the BMC's bay numbers, a bay
is `Empty` only when a complete disk list was read. Otherwise it is `Unknown`,
and a warning says what is missing:

- **The BMC could not be read, or did not return the disks of a RAID
  controller:** open the BMC's own storage page to see if it lists them, then
  refresh.
- **Disks fit no bay in this layout:** the BMC or RAID card uses other bay
  numbers than the layout. Choose another enclosure layout in Admin, or find
  the disk by its serial number at the chassis and assign the bay by hand.
- **Disks listed by the BMC are not drawn:** no first BMC bay number was confirmed,
  so the bays are filled in the order of the BMC's list, and a RAID controller
  could not be read. Check the BMC's storage page, or choose a layout with BMC
  bay numbers.

If the BMC gives no list of RAID controllers, the app uses the disks from its
Redfish interface. They have no serial numbers. Without fixed bay
numbers they can also be in another bay than shown, so check at the chassis.

History keeps the last known disk of a bay that was not read.

The app signs in to the BMC web page once per inventory refresh, light status
check or light change, and signs out again. It waits at most three seconds for the
sign-out. If the BMC doesn't answer it, that session stays open until the
BMC's own session timeout. How many sessions a BMC allows depends on its
firmware and is not documented here. If you can't sign in to a BMC page while
the app is running, check its session list or session timeout.

### Legacy unscoped mappings after an upgrade

Legacy `default:{slot}` mappings are used only when one system is configured and
exactly one physical enclosure is discovered. That is the only case where the
old row can be attributed without choosing between systems or enclosures.

If disks are visible but no physical enclosure can be identified, the UI groups
only the known disk evidence in a system-scoped virtual inventory. Its order is
not a physical bay or slot map, and legacy mappings are not applied. The stored
rows are retained. After enclosure discovery is restored, select the affected
physical enclosure and re-save each mapping so it is stored with system and
enclosure scope. Multi-system and multi-enclosure deployments likewise deny the
legacy fallback and show one bounded warning with the affected count and the same
re-save guidance.

## The UI says a sudo command is not allowed

That means the app tried to run a command the SSH user cannot execute.

Fix it by:

- adding the exact command to sudoers
- or deciding you do not want that feature on that host

Do not broaden sudo more than needed.

## Main-UI writes return 401 or 403

In Basic mode, `Main UI authentication required.` means the page is signed out
or the credentials are wrong. Sign in again on that page. A cross-origin error
means `APP_PUBLIC_ORIGIN` does not exactly match the scheme, host, and port in
the browser address bar.

`... only accepts changes from an IP address, localhost or a name listed in
ADMIN_ALLOWED_HOSTS` means the page was opened by a DNS name that is not
listed and no public origin is set. Add the name to `ADMIN_ALLOWED_HOSTS` in
`.env` (names only, comma-separated), or open the page by IP, then recreate the
containers. The same message and fix apply to the admin service.

## Admin mutations return 403

`This page was opened at ..., but the admin service only accepts changes from
...` means the browser origin does not match the admin address. The message
names both addresses. Without `ADMIN_PUBLIC_ORIGIN`, the service compares it with
the request's own scheme, host, and port. Reverse-proxy deployments can set
`ADMIN_PUBLIC_ORIGIN` to the exact public address shown in the browser, with no
path. Basic mode requires that setting and refuses to start if it is empty or
malformed.

## Full backup returns 400

`Plaintext backup export is disabled.` means an unsanitized export was requested
without encryption. Enable encryption. Set
`ADMIN_ALLOW_PLAINTEXT_BACKUP_EXPORT=true` only for an intentional,
access-restricted workflow; the override does not make the archive safe to share.

## Saves fail and the history service keeps restarting

Docker creates a missing bind mount as `root:root`. A service running under a
non-root identity, such as with the optional `docker-compose.nonroot.yml`
overlay, may then be unable to write. The base Compose UI and history services
run as root; do not assume every deployment uses UID 10001. Symptoms include:

- Every mapping or alias save fails with
  `Could not save: the data folder is not writable by the app. See
  Troubleshooting.` (HTTP 503). Before v0.24 this was a generic HTTP 500.
- The main UI `/healthz` answers HTTP 503 with `status: down` and the same
  `Cannot write to ...` line in `problems`. The container healthcheck probes
  `/livez`, so Docker does not restart it or mark it unhealthy for this.
- For example, with the optional overlay's default app identity and a root-owned
  history directory, the history service logs
  `Cannot write to /app/history (owned by uid 0, running as uid 10001). On the
  Docker host, for write access to ./history, follow the guarded ownership
  procedure in Troubleshooting
  (wiki/Troubleshooting.md#a-non-root-container-gets-permission-denied). Stop
  every writer and keep them stopped during repair; do not recursively change
  segmented history.`, retries a few times with growing backoff, and then stops
  with that same line instead of looping a traceback.

The diagnostic names both the container path and its host bind source. Follow the
[guarded ownership procedure](#a-non-root-container-gets-permission-denied)
below using your actual configured identities and mounts. Do not apply a
blanket ownership change or restart writers before completing that procedure.
Creating bind directories before first startup avoids Docker creating them as
root, but their ownership and modes must still suit the configured services.

## A non-root container gets permission denied

The default `docker-compose.yml` runs the UI and history as root, so a normal
image update needs no ownership change. Non-root services come only from the
optional `docker-compose.nonroot.yml` overlay. If you added that overlay and a
service now reports `permission denied`, check the bind mounts' ownership.
Before repairing ownership:

- Use the configured `APP_UID`, `APP_GID` and separate `BACKUP_UID`. If `.env`
  sets them, set the same shell values below; shell variables do not read `.env`.
- If `HISTORY_SEGMENT_CATALOG_PATH` is set, do not run a recursive change over
  the segmented history tree; follow
  [[Backup, Restore, and Debug Bundles|Backup-Restore-and-Debug-Bundles]] instead.
- Use the same Compose project name and ordered files you used to start the stack.
  Stop every writer, including the Compose services and any host job that writes
  under this folder, and keep them stopped until the repair finishes.
  `COMPOSE_PROFILES='*' docker compose down` alone does not stop host jobs or other deployments.
- Keep `config/backup-secrets` excluded and preserve the separate backup identity
  for `backup-status`.

For non-segmented bind mounts, work on the Docker host in the directory that
contains the deployment's `config`, `data`, `logs` and `history` directories.
Use this procedure only for those bind sources. Stop if they contain nested
mounts or another user or process can change the tree during repair.

With a published image and no repository checkout, download the standalone
helper as your own user into a private temporary file outside the deployment.
This copy is pinned to a specific revision. **Stop if the checksum check does
not print `OK`.** Do not run an unverified download as root.

```bash
unset helper
if download="$(mktemp)" &&
   curl -fsS -o "$download" https://raw.githubusercontent.com/gcs8/truenas-jbod-ui/768518431c6d14abae7d25cb8617681bb3ce317b/scripts/prepare_nonroot_bind_mounts.py &&
   printf '%s  %s\n' 5200375fa82e19ba0b03e61484d8b7a78d63f126028630ff6d47a117e6c425f6 "$download" | sha256sum --check -; then
    helper="$download"
else
    rm -f -- "$download"
    unset download
    false
fi
```

With a trusted source checkout, set `helper` to the absolute path of its
`scripts/prepare_nonroot_bind_mounts.py` instead. In either case keep the
helper outside directories writable by the services. Use the same shell for
the remaining steps. For the base file plus non-root overlay:

```bash
COMPOSE_PROFILES='*' docker compose -f docker-compose.yml -f docker-compose.nonroot.yml down
app_uid="${APP_UID:-10001}"
app_gid="${APP_GID:-10001}"
backup_uid="${BACKUP_UID:-1000}"
```

Run the dry check first. The helper checks known app config paths, not all of
`config`, and never enters `config/backup-secrets`. It refuses symlinks and
multiply-linked regular files in the paths it manages.

```bash
sudo python3 -I "${helper:?download and verify helper first}" . --uid "$app_uid" --gid "$app_gid"
```

Only after `preflight=ok`, apply the app ownership and modes (`0770` for
directories, `0640` for files under `config/ssh`, `0660` for other files):

```bash
sudo python3 -I "${helper:?download and verify helper first}" . --uid "$app_uid" --gid "$app_gid" --apply
```

The helper leaves `backup-status` alone. After a successful apply, prepare
that directory for the separate backup identity, without changing its contents.
Keep writers stopped for this step too. Opening the directory refuses a symlink;
both changes use that same descriptor.

```bash
sudo python3 -I - "$backup_uid" "$app_gid" <<'PY'
import os
import sys

uid, gid = map(int, sys.argv[1:])
if not (0 <= uid < 0xFFFFFFFF and 0 <= gid < 0xFFFFFFFF):
    raise SystemExit("expected numeric IDs in the range 0 through 4294967294")
try:
    os.mkdir("backup-status", 0o700)
except FileExistsError:
    pass
fd = os.open("backup-status", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
try:
    os.fchown(fd, uid, gid)
    os.fchmod(fd, 0o2750)
finally:
    os.close(fd)
PY
```

Before restarting, check the two kinds of SSH files separately:

- **Private keys:** `--apply` sets files under `config/ssh/` to `0640` owned
  by `APP_UID:APP_GID`, so `/healthz` stays healthy and the backup group keeps
  read access. If a configured private key sits outside `config/ssh/` or is
  intentionally owned by `root:APP_GID`, tighten that key (not its `.pub` file)
  via `O_DIRECTORY | O_NOFOLLOW` and `os.fchmod` to `0600` for `APP_UID`-owned
  keys or `0640` for `root:APP_GID` keys, and stop on any other ownership. See
  [Docker host key setup](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/SSH_READ_ONLY_SETUP.md#docker-host-key-setup).
- **Known hosts:** If SSH cannot load `data/known_hosts` (or the file named by
  `ssh.known_hosts_path` / `SSH_KNOWN_HOSTS_PATH`), verify that the UI can read
  a regular file, not a directory. With strict checking on every enabled SSH
  system sharing it, create the file (possibly empty) before mounting the
  folder read-only in the UI. Admin can save verified keys with **Trust this host key**
  if it can write to the folder. Automatic pinning needs UI write access too.

On any error, leave writers stopped and inspect the reported path; do not
bypass a refusal. Once the repairs succeed, remove the temporary helper with
`rm -f -- "$download" && unset download helper` if you downloaded it. Skip
this cleanup for a source checkout. Restart with your original project, files
and profiles, for example:

```bash
docker compose -f docker-compose.yml -f docker-compose.nonroot.yml up -d
```

To undo the overlay, drop it from the `-f` chain; root-run services still read
files owned by the app identity.

`--apply` takes the deployment writer fence, a
`writer-fence` folder next to `data`, exclusively for the whole check and
change. It refuses to start while any service holds the fence, and a service
started during the run, for example by a concurrent `docker compose up`, waits
until it finishes. Services started from this release's Compose files hold the
fence for their whole life, so run `COMPOSE_PROFILES='*' docker compose down` first. Wrap any host job
that writes under this folder in `flock --shared ./writer-fence <command>` so it
takes the same lock.

Stop every writer that does not hold the fence before `--apply` and keep it
stopped until it finishes: services started from an older Compose file without
the `./writer-fence` mount, one-off `docker compose run --entrypoint ...`
commands, and host jobs not wrapped in `flock`. The helper's hard link checks
are point-in-time and do not protect against files linked or renamed by such a
writer during the run. Do not use recursive `chmod 777`.

## Saving bay mappings

Saving, clearing or importing bay mappings holds a writer lock on a lock file
beside the mapping file: `data/slot_mappings.json.lock` next to
`data/slot_mappings.json` in the default layout. It keeps two writers from
losing each other's changes. A save that cannot hold it is refused (HTTP 503),
and the mappings are not changed. Reading mappings does not need the lock.
There is no setting that saves without it. The app log line starting
`Mapping change refused` names the lock file and the cause.

| The page says | What it means |
| --- | --- |
| `another bay mapping save is in progress` | Another save, clear or import of the same mapping file, from this or another app process, held the lock past the 2 s wait. Save again when it finishes. If it never clears, look for a stuck process using the same data folder. |
| `a file lock could not be taken on the storage holding the mapping file` | The lock call failed. The storage may not provide file locks, or the host may be short of lock resources; the message cannot tell which. See [When a file lock could not be taken](#when-a-file-lock-could-not-be-taken) below. |
| `the mapping lock file could not be opened as a regular file` | Usually a directory, link, FIFO or other non-file sits at the lock file's name. A link loop higher in the path to the data folder gives the same message, so check the folder first. Check in the order below. |
| `the mapping lock file cannot be opened for writing` | Something existed at the lock file's name and opening it for writing was refused. This message alone does not show the lock file is at fault: the data folder's permissions, or something that is not a regular file at that name, give the same refusal. Check in the order below. |

To repair the lock file's name or permissions:

1. Stop every service that writes mappings: `COMPOSE_PROFILES='*' docker compose down`, plus any
   other deployment or host job that uses the same data folder. Keep them
   stopped until step 4.
2. Keep the mapping file. Copy `data/slot_mappings.json` somewhere safe first;
   do not delete or edit it.
3. Check in this order, and fix the first thing that is wrong:
   1. The app's user can enter and write the data folder (`data/`): its owner
      and mode, as in
      [A non-root container gets permission denied](#a-non-root-container-gets-permission-denied).
   2. `data/slot_mappings.json.lock` is a regular file (not a pipe, folder or
      link): `ls -ld data/slot_mappings.json.lock` starts with `-`. If it is
      not, move it out of the way, for example
      `mv data/slot_mappings.json.lock data/slot_mappings.json.lock.obstruction`,
      then inspect it at leisure.
   3. Only then its owner and mode: give the regular lock file the app's owner
      and mode `0660`, as in the same section.
4. Start again with `docker compose up -d` and save the mapping again. A missing
   lock file is created by the next save.

Do not delete an ordinary lock file while the services run: a running writer
may hold it, and a new file would not keep the next writer out. With every
writer stopped it is safe to remove; the next save recreates it.

### When a file lock could not be taken

The lock call can fail for two reasons, and the message is the same for both:

- The host is short of lock resources (for example, the kernel ran out of
  lock records). Saves work again once it recovers. Try the save again, and
  look at the host (its log, memory, processes holding many locks) before
  moving anything.
- The storage does not provide file locks, for example an NFS mount without a
  lock manager. Then every save is refused the same way, also after a restart
  of the app.

Do not move the data folder after one refusal. Only when saves keep failing
this way, also after a restart, and the host is healthy, move the mapping
directory to storage whose file locks work, such as a local disk on the Docker
host:

1. Stop every service that writes mappings (`COMPOSE_PROFILES='*' docker compose down`).
2. Copy the data folder, with `slot_mappings.json`, to the new location.
3. Point every `./data` bind mount in your Compose files at the new location.
4. Start again with `docker compose up -d`.

Some network shares accept a lock without enforcing it between clients (NFS
mounted with local-only locks, older SMB). Saves then succeed, but two app
hosts writing the same share are not kept apart. Run one writer per mapping
file there.

## Running more than one copy on the same folder

Two copies may use one folder at the same time, for example during a Kubernetes
rolling update or with several web workers.

- **Main UI:** bay assignments, friendly names and saved disk details are each
  saved by one process at a time, using a lock file next to the data file
  (`sas_fabric_aliases.json.lock`, `slot_detail_cache.json.lock`). If another
  process keeps one for more than 2 s, a friendly name save asks you to try
  again. A disk detail save is skipped with a warning in the log, and the next
  reading saves it.
- **History:** every copy answers, and one copy per database collects. The
  others say `This copy of History is not collecting because another one is.`,
  also when you ask them for a manual refresh. They show the time of its last
  collection and any lasting problem it reported after that one. When the
  collecting copy stops, is killed or fails a collection, another one takes over
  within 30 seconds.
- **A copy that hangs** keeps the collector lock, so the others can't take over.
  After two missed intervals plus the longest retry delay (25 minutes with the
  defaults) they report `degraded`. Stop or restart the copy that hangs. A
  collection or index build that takes longer than that shows the same message
  until it ends.
- **The History lock file** is `.<database-name>.collector.lock`, next to the
  database. Don't delete it while History runs, or two copies may collect.
- **If a lock can't be used,** because the storage has no file locks or the lock
  file can't be opened, names, disk details and History go on without it and the
  log says so once. Run only one copy there. Bay assignments are refused without
  their lock, as described above.

## SCALE shows a generic runtime profile

That usually means:

- no built-in profile was matched
- or the system config is missing explicit `enclosure_profiles`

Fix it by binding the known enclosure IDs to the front/rear built-in profiles.

Example:

```yaml
enclosure_profiles:
  "500304800000b1ff": supermicro-ssg-6048r-front-24
  "500304800000b2ff": supermicro-ssg-6048r-rear-12
```

## A Linux host has no SES devices

That is not fatal.

It means:

- no SES slot mapping from `/dev/sg*`
- likely no SES-driven LED control

The host can still be useful as:

- an SSH inventory target
- a profile-driven physical layout
- an `mdadm` or NVMe topology target

## SMART fields are missing

Check whether:

- the platform exposes them at all
- SSH enrichment is enabled
- `smartctl` sudo is allowed
- `nvme-cli` sudo is allowed for Linux NVMe enhancement

## SMART Status says "no clear result"

The disk's health text is neither a pass nor a failure the app knows. The text
in brackets is what the disk or the platform reported, for example
`UNKNOWN!`, `STANDBY` or a temperature warning. Such a disk isn't shown as
healthy and isn't counted as failed. To see more, run `smartctl -x` on the
host for that disk.

`FAILED` with a text in brackets is a failed disk, and the text is what the
source that reported the failure said.

If a disk is read from two sources, for example QuantaStor and `smartctl` over
SSH, a failure from either one counts. Otherwise the page shows what the first
source said.

## The history button is missing

The UI reports `History is off (not listed in COMPOSE_PROFILES)` when the
Compose service name is missing and `.env` does not select it. If you want
history, add `history` to the list. If it is already listed, check the service:

```bash
docker compose ps
docker compose logs --tail=150 enclosure-history
curl http://localhost:8081/livez
```

Start or update it with:

```bash
docker compose pull
docker compose up -d
```

## History says permission denied or readonly database

`Permission denied: '/app/history/history.db'` or `attempt to write a readonly
database` in the history log means the `history` folder or the database file is
not writable by the user the container runs as. With the default Compose file
that is root, so check for a read-only mount or file system first. With the
non-root overlay it is `APP_UID:APP_GID`; fix ownership as described in
[A non-root container gets permission denied](#a-non-root-container-gets-permission-denied).
Do not use `chmod 777`.

## History refuses to start after changing HISTORY_BIND_ADDRESS

`Configuration error: HISTORY_BIND_ADDRESS is not loopback.` in the history log (before v0.24:
`Non-loopback history exposure requires refresh token mode.`) means `HISTORY_BIND_ADDRESS` is no longer loopback but the token settings are
missing. Set token mode, a token and `HISTORY_PUBLIC_ORIGIN` together as shown in
[[Docker and GHCR Deployment|Docker-and-GHCR-Deployment]], then recreate the
container:

```bash
docker compose up -d --force-recreate enclosure-history
```

To go back to localhost only, remove `HISTORY_BIND_ADDRESS` from `.env` and
recreate the container the same way.

## The admin page is missing

The Admin service is optional. Check `COMPOSE_PROFILES` in `.env` if you expected plain `up` to start it:

```bash
docker compose ps
docker compose logs --tail=150 enclosure-admin
curl http://localhost:8082/livez
```

Start or update it with:

```bash
docker compose pull enclosure-admin
docker compose up -d enclosure-admin
```

Then open (use the host's IP address or `localhost`, or list a hostname in `ADMIN_ALLOWED_HOSTS` in `.env` so Admin accepts saves):

```text
http://<docker-host-ip>:8082
```

## The browser keeps showing old UI

Try these in order:

1. hard refresh the browser tab
2. open a private/incognito tab
3. pull the current published image and recreate the container

```bash
docker compose pull
docker compose up -d
```

If the container is already current but the browser still looks stale:

```bash
docker compose restart enclosure-ui
```

Only use `--build` or `docker-compose.dev.yml` if you intentionally cloned the
repo and are running a source-build setup.

## Multipath or pool grouping looks wrong on CORE

Check whether the SSH user can run:

```text
gmultipath list
camcontrol devlist -v
zpool status -gP
```

Those are the commands that usually fill in the missing context.
