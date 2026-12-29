# Docker and GHCR deployment

This page is the copy/paste deployment runbook for the published Docker image.

GHCR is GitHub's container registry. For this project it means:

- no repo clone for normal installs
- no local image build for normal updates
- the same image tag runs the main UI, history sidecar, and Admin service
- public pulls from `ghcr.io/gcs8/truenas-jbod-ui` do not require
  `docker login`

For the shortest first install, use [[Quick Start|Quick-Start]]. Use this page
when you want the fuller Docker runbook: tag pinning, sidecars, updates,
health checks, and the persistent folders to keep.

## Normal install shape

Pick a folder on the Docker host and keep the Compose file, `.env`, config, and
runtime data there. The examples below use `/docker-local/truenas-jbod-ui`.

```bash
sudo mkdir -p /docker-local/truenas-jbod-ui
sudo chown "$USER":"$USER" /docker-local/truenas-jbod-ui
cd /docker-local/truenas-jbod-ui
mkdir -p config/ssh data history/backups/long-term logs
```

Download the v0.24.11 Compose file:

```bash
curl -fsSL \
  -o compose.yaml \
  https://raw.githubusercontent.com/gcs8/truenas-jbod-ui/v0.24.11/docker-compose.yml
```

Create a minimal `.env` for one TrueNAS system:

```bash
umask 077
cat > .env <<'EOF'
APP_PORT=8080
JBOD_UI_IMAGE=ghcr.io/gcs8/truenas-jbod-ui:v0.24.11

TRUENAS_HOST=https://truenas.example.local
TRUENAS_API_KEY=replace_me
TRUENAS_PLATFORM=core
TRUENAS_VERIFY_SSL=false

SSH_ENABLED=false
EOF
chmod 600 .env
```

Pull and start:

```bash
docker compose pull
docker compose up -d
```

This first-install example pairs the v0.24.11 Compose file and image. Later
image-only updates preserve the existing compatible Compose file. For immutable
pins, follow the [source commit and image digest checks](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/AGENT_INSTALL.md#2-check-docker-resolve-the-release-and-prepare-the-files).

Open:

```text
http://your-docker-host:8080
```

The default setup has no login. Anyone who can reach the published main or
admin port can use the controls available there. Do not publish those ports
directly to the Internet. Confirm the UI and health endpoints work before adding
optional hardening.

## Legacy history publication migration

If you retain the v0.22.2 Compose file while updating the image, follow the
[explicit history Compose migration](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/HISTORY_COMPOSE_MIGRATION.md).
It forwards the published address without replacing deployment customizations
or changing loopback and network-auth defaults. An image-only update cannot
supply metadata that the old history service never receives.

## Optional hardening after startup

To opt into Basic authentication, set shared credentials and the exact browser
origins:

```dotenv
ADMIN_AUTH_MODE=basic
ADMIN_AUTH_USERNAME=operator
ADMIN_AUTH_PASSWORD=replace-with-a-long-random-secret
APP_PUBLIC_ORIGIN=https://storage-ui.example.local
ADMIN_PUBLIC_ORIGIN=https://storage-admin.example.local
```

In Basic mode, both origin settings are required. Basic mode protects all admin
pages and persistent or hardware-changing main-UI writes while reads remain
anonymous. Use HTTPS through a reverse proxy or an encrypted private network;
Basic credentials are not encrypted by HTTP itself.

Each live page starts signed out. Use its in-page sign-in before a write. The
browser holds the credentials only in page memory, sends them only to
same-origin verification and mutation routes, and clears them on reload or
sign-out. Separate tabs and the dedicated Storage Fabric page require their own
sign-in.

Firewall rules and network segmentation can restrict who reaches the app, but
they do not authenticate a client. Use an HTTPS reverse proxy or encrypted
network path when traffic leaves the Docker host. To verify the appliance
certificate with a private CA, follow
[[Advanced Configuration|Advanced-Configuration]]. Add SSH only after API access
works and only when you want the enrichment or hardware controls described in
[[SSH Setup and Sudo|SSH-Setup-and-Sudo]].

## Optional file-backed secrets

The base Compose file keeps `.env` compatibility. For service-scoped secret
files, download `docker-compose.secrets.yml` from the same version tag as the
base Compose file and create its ignored source directory:

```bash
umask 077
mkdir -p secrets
$EDITOR secrets/truenas_api_key
$EDITOR secrets/truenas_api_password
$EDITOR secrets/ssh_password
$EDITOR secrets/ssh_sudo_password
$EDITOR secrets/admin_auth_password
$EDITOR secrets/history_refresh_token
chmod 600 secrets/*
```

Create all six files before applying the overlay. An unused optional secret
may be an empty private file. Do not set a blank `_FILE` path: that is treated
as a startup error. The overlay mounts appliance, SSH, admin-auth, and history
refresh secrets only into the services that consume them: the history refresh token
reaches UI and history, but not admin or scheduled backup.

Supported variables are `TRUENAS_API_KEY_FILE`,
`TRUENAS_API_PASSWORD_FILE`, `SSH_PASSWORD_FILE`,
`SSH_SUDO_PASSWORD_FILE`, `ADMIN_AUTH_PASSWORD_FILE`, and
`HISTORY_REFRESH_TOKEN_FILE`. A file-backed value
takes precedence over its direct environment value. The loader rejects
symlinks, non-regular or group/world-writable files, invalid UTF-8, NUL,
and values larger than 64 KiB. It preserves whitespace except one final LF or
CRLF.

Start with both Compose files:

```bash
docker compose -f compose.yaml -f docker-compose.secrets.yml pull
docker compose -f compose.yaml -f docker-compose.secrets.yml up -d
```

Use both files each time you start or recreate a service, Admin included. A
save in Admin can only keep a key or password that Admin gets too. See
[[Moving a single system into systems|Advanced-Configuration#moving-a-single-system-into-systems]].

This compatibility path applies only to the top-level single-system process
variables. It does not externalize saved multi-system or BMC credentials from
`config/config.yaml`. Keep that file and admin-generated backups protected.

To roll back, stop the project with its secrets overlay still selected:

```bash
COMPOSE_PROFILES='*' docker compose -f compose.yaml -f docker-compose.secrets.yml down
```

Then omit `docker-compose.secrets.yml`, restore the matching direct values in
`.env`, confirm `chmod 600 .env`, and recreate your usual services. The base
Compose file is unchanged by the overlay.

## What stays on your host

The image is disposable. Your local folder is the part you keep.

| Path | Why it matters |
| --- | --- |
| `compose.yaml` | service definitions and volume mounts |
| `.env` | image tag, ports, first system, and runtime knobs |
| `config/` | saved systems, profiles, TLS trust, runtime overrides |
| `config/ssh/` | SSH keys mounted read-only into the containers |
| `data/` | app cache and local support data |
| `history/` | history sidecar SQLite DB and backups |
| `logs/` | app log files when file logging is enabled |

Back up this folder, not the container image.

## Update

In the deployment folder, change the existing `JBOD_UI_IMAGE` assignment in
`.env` to the target release tag or immutable digest, then pull and recreate:

```bash
${EDITOR:-vi} .env
docker compose pull
docker compose up -d
```

Editing the pin is required when it names an older version or digest. Keep the
existing Compose files, configuration, authentication, origins, and bind
addresses. Do not download a replacement Compose file for a normal image update.

Keep the same ordered `-f` files for both commands, including any secrets or
non-root overlay. Keep the profiles you want in `.env`, for example
`COMPOSE_PROFILES=history`. Do not list `admin` or the one-shot `backup` worker
unless you want the next plain `up` to start them.

Check `docker compose ps` and each enabled service's `/healthz` after startup.
Review release compatibility notes and keep a verified backup before updating.

Required application migrations run by themselves. The UI and history services
apply their own schema and durable-state migrations while they start, and
repeating a start after a successful migration does no migration work again, so
a normal update never needs a migration command, an ownership change, or any
other manual repair step.

If a migration is interrupted -- a host reboot, an out-of-memory kill, or an
`up -d` during one -- the next start finishes it automatically before history
opens the database. When that automatic recovery cannot complete, history stays
up but stops serving, leaves the database exactly as recovery found it, and
reports one line explaining why at `/healthz`; the service log carries the
recovery error. Read that line before doing anything else, and restore from a
verified backup as described in
[[Backup, Restore, and Debug Bundles|Backup-Restore-and-Debug-Bundles]] if it
asks you to. Do not run the advanced segmented-history maintenance scripts as
part of a routine upgrade.

### Rolling back a release

Rolling back is the update procedure with the previous pin. Record the tag or
digest you are on before every update: `docker compose images`.

1. Stop the stack: `COMPOSE_PROFILES='*' docker compose down` with the same project name and ordered `-f` files you start it with.
2. Set `JBOD_UI_IMAGE` in `.env` back to the recorded tag or digest.
3. `docker compose pull` and `docker compose up -d`, again with the same files
   and your normal `.env` profile selection.
4. Check `docker compose ps` and each enabled service's `/healthz`.

Keep the Compose files, configuration, origins, and bind addresses you were
running. An image rollback changes the running code only.

Durable data is not rolled back with the image. Configuration and mappings
under `./config` and `./data`, and the history database under `./history`, stay
as the newer version left them; a newer on-disk history schema is not reverted
by starting an older image. If the older release cannot open the newer
database, stop the stack as in step 1 and restore the history database from a scheduled
backup as described in
[[Backup, Restore, and Debug Bundles|Backup-Restore-and-Debug-Bundles]] before
starting it again. Ownership and modes applied to bind mounts by a hardening
step are also left in place; root-compatible images still read them.

## Optional container hardening

The production base is root-compatible for existing root-owned UI, history, and
admin bind mounts. It does not require ownership migration during image updates.
`docker-compose.nonroot.yml` opts into non-root UI/history, read-only root
filesystems, a temporary `/tmp`, dropped capabilities, no-new-privileges, and
read-only UI configuration. Admin retains only `CHOWN` and `FOWNER` capabilities
with the configured application group. The optional backup job retains its
separate identity, no-network mode, read-only filesystem, and scoped mounts.

Adopt this overlay separately, after checking bind-mount ownership using the
[non-root troubleshooting steps](Troubleshooting.md). Download the overlay from
the reviewed release/source revision that supplies these safeguards, then keep
it in every Compose command, for example:

```bash
docker compose -f compose.yaml -f docker-compose.nonroot.yml pull
docker compose -f compose.yaml -f docker-compose.nonroot.yml up -d
```

Do not remove a currently active hardening or secrets overlay during an update.

## Pick an image reference

For most home labs, start with:

```dotenv
JBOD_UI_IMAGE=ghcr.io/gcs8/truenas-jbod-ui:latest
```

That tracks the newest published stable image.

If you want slower, more deliberate updates, select a release tag first:

```dotenv
JBOD_UI_IMAGE=ghcr.io/gcs8/truenas-jbod-ui:v0.24.11
```

Useful tag shapes:

| Tag | Use it when |
| --- | --- |
| `latest` | you want the newest stable published image |
| `v0.24.11` | you want the image currently labeled with that GitHub release |
| `0.24.11` | you want the same stable release without the `v` prefix |
| `dev` | you want the newest prerelease, such as `v0.24.0-beta.1`, and accept churn |

Every registry tag is a mutable pointer, including `latest`, version tags, and
`sha-...` tags. Only a digest reference is immutable:

```dotenv
JBOD_UI_IMAGE=ghcr.io/gcs8/truenas-jbod-ui@sha256:<64-hex-digest>
```

Resolve the digest for the tag you intend to deploy, then place the full
`name@sha256` reference in `.env` when you need an immutable image selection.

## Main UI

The main UI runs by default:

```bash
docker compose pull
docker compose up -d
```

Open:

```text
http://your-docker-host:8080
```

Health checks:

```bash
curl http://your-docker-host:8080/livez
curl http://your-docker-host:8080/healthz
```

`/livez` should answer quickly when the container is alive; the image
healthcheck probes it. `/healthz` is the better operator view when the UI is up
but a backend, host, cache, or sidecar looks suspicious. It answers HTTP 200
with `status: ok` or `status: degraded` (a remote TrueNAS API, SSH, BMC, or the
history service is unhealthy, or the UI cannot save host keys automatically).
Strict checking allows read-only pins. HTTP 503 with `status: down` indicates
a local fault such as an unwritable data folder or unreadable pins. See
[[Troubleshooting]] for the full table.

With several saved systems, `status` and the HTTP code cover only the default
system (`scope: default_system`). The `systems` list adds one row per saved
system (`id`, `label`, `default`, `status`, `summary`, `last_updated`) from its
cached inventory, so a failing non-default appliance shows up there without
turning `/healthz` degraded or failing an update health gate. A system that has
not been opened since startup, or since a config change to that system, reads
`unknown`.

## Optional history sidecar

Turn on history when you want slot-history charts, timeline heat maps, and
offline snapshots with historical samples. Add `history` to `COMPOSE_PROFILES`
in `.env`, then run:

```bash
docker compose pull
docker compose up -d
```

The main UI stays on `:8080`. The history sidecar listens on
`127.0.0.1:8081` by default and stores its database at:

```text
./history/history.db
```

Open the sidecar dashboard from the Docker host:

```text
http://127.0.0.1:8081
```

If Docker is on another machine, leave it bound to localhost unless you have a
reason to expose it. A tunnel or reverse proxy needs no configuration change.

Binding the sidecar off loopback is not a single setting. The history service
refuses to start on a non-loopback address unless refresh requests are
authenticated by token and one exact browser origin is configured, and it says
so on stdout: `Configuration error: HISTORY_BIND_ADDRESS is not loopback.` followed by the variables to set.
Set all four values in `.env` together, then recreate the service:

```dotenv
HISTORY_BIND_ADDRESS=0.0.0.0
HISTORY_REFRESH_AUTH_MODE=token
HISTORY_REFRESH_TOKEN=<a long random string>
HISTORY_PUBLIC_ORIGIN=http://your-docker-host:8081
```

```bash
docker compose up -d
```

Use `HISTORY_REFRESH_TOKEN_FILE` with the secrets overlay instead of an inline
token where the file is available. `HISTORY_PUBLIC_ORIGIN` must be an absolute
`http://` or `https://` origin: the scheme, host, and port a browser actually
uses, with no path. Leaving any of the three companion values unset makes the
container exit at startup and the history button disappears from the main UI.
Binding a service to `0.0.0.0` makes it reachable on every interface unless
host or network controls restrict it; review that exposure first.

Use [[History and Snapshot Export|History-and-Snapshot-Export]] for the visual
walkthrough.

### Optional history permission repair

This is a separate repair procedure, not an image-upgrade requirement.
Automatic history permission repair is **disabled by default**. The sidecar
does not silently widen `history/`, the SQLite database, or its WAL/SHM files.
Prefer fixing the host directory's owner and group deliberately. Before a
migration, stop history and record the current ownership and modes:

```bash
docker compose stop enclosure-history
stat -c '%U:%G %a %n' history history/history.db 2>/dev/null || true
```

If a one-time in-container mode repair is required, set these values in `.env`:

```dotenv
HISTORY_PERMISSION_REPAIR_ENABLED=true
HISTORY_SHARED_DIR_MODE=0770
HISTORY_SHARED_FILE_MODE=0660
```

Modes use octal digits. Configured modes are not world-writable. Start history, verify
the recorded paths and `/healthz`, then set
`HISTORY_PERMISSION_REPAIR_ENABLED=false` and recreate the sidecar so later
read-only failures remain visible instead of triggering another chmod:

```bash
docker compose up -d enclosure-history
stat -c '%U:%G %a %n' history history/history.db
curl -fsS http://127.0.0.1:8081/healthz
```

To **roll back the permission repair**, stop the sidecar, disable repair, restore the owner/group and
modes recorded before migration, restore the previous image tag if needed, and
recreate `enclosure-history`. Do not use `0777` or `0666` as a workaround.

## Optional Admin service

Turn on admin when you want guided setup, storage-view editing, backup/restore,
runtime controls, or the profile builder:

Before starting it, read the
[Admin trust boundary](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/ADMIN_TRUST_BOUNDARY.md).
The default setup has no login. Anyone who can reach port `8082` can change
configuration and control the app's containers. The mounted Docker socket gives the sidecar
host-level container authority while it runs, and it keeps running until you
stop it. Restrict the port, turn on Basic sign-in or set the timer below.
Auto-stop limits exposure; it is not authentication.

In Basic mode, set `APP_PUBLIC_ORIGIN` and `ADMIN_PUBLIC_ORIGIN` to the exact
addresses shown in the browser. The example earlier on this page includes all
required values.

**System Setup** in the main UI then opens `ADMIN_PUBLIC_ORIGIN`. Set
`ADMIN_PUBLIC_URL` only if your proxy serves Admin under a path.

```bash
docker compose pull enclosure-admin
docker compose up -d enclosure-admin
```

Open (use the host's IP address or `localhost`, or list a hostname in `ADMIN_ALLOWED_HOSTS` in `.env` so Admin accepts saves):

```text
http://<docker-host-ip>:8082
```

Admin keeps running until you stop it. To make it stop by itself, set how many
seconds it may run in `.env`, for example one hour:

```dotenv
ADMIN_AUTO_STOP_SECONDS=3600
```

The application default is `0`, which means no timer, and the Compose files use
`0` too. Compose files up to v0.24.8 use `3600`. Negative or malformed values
fail startup validation. After changing the value, recreate the admin container:

```bash
docker compose up -d --force-recreate enclosure-admin
```

Use [[Admin UI and System Setup|Admin-UI-and-System-Setup]] for the walkthrough.

## Start everything

For the main UI, history and admin, set `COMPOSE_PROFILES=history,admin` in `.env`:

```bash
docker compose pull
docker compose up -d
```

## Ports

| Service | Default host port | Notes |
| --- | --- | --- |
| main UI | `8080` | set `APP_PORT` to change it |
| history sidecar | `8081` | binds to `127.0.0.1` unless `HISTORY_BIND_ADDRESS` changes |
| Admin service | `8082` | set `ADMIN_PORT` to change it |

Keep the history sidecar localhost-only unless you actually need to scrape or
open it from another machine.

## Logs and operations hooks

For a quick local read:

```bash
docker compose logs --tail=150 -f
```

For one service:

```bash
docker compose logs --tail=150 -f enclosure-ui
docker compose logs --tail=150 -f enclosure-history
docker compose logs --tail=150 -f enclosure-admin
```

Day-two logging, syslog, Prometheus/OpenMetrics, and Grafana notes live in:

- [[Operations, Logging, and Metrics|Operations-Logging-and-Metrics]]

Common knobs:

```dotenv
LOG_FORMAT=text
METRICS_ENABLED=true
METRICS_PATH=/metrics
HISTORY_BIND_ADDRESS=127.0.0.1
```

## Common fixes

If Compose complains about missing `.env` values, create or repair `.env` in
the same folder as `compose.yaml`.

If the app starts but cannot talk to TrueNAS, check:

- the `TRUENAS_HOST` URL
- the API key
- Docker-host network access to TrueNAS
- whether the TrueNAS certificate needs `TRUENAS_VERIFY_SSL=false` or a trusted
  CA bundle

If the browser still shows an old UI after an update:

```bash
docker compose pull
docker compose up -d
docker compose restart enclosure-ui
```

Then hard-refresh the browser tab.

For more symptom-driven fixes, use [[Troubleshooting]].

## Related pages

- [[Quick Start|Quick-Start]]
- [[Visual Tour|Visual-Tour]]
- [[Operations, Logging, and Metrics|Operations-Logging-and-Metrics]]
- [[Admin UI and System Setup|Admin-UI-and-System-Setup]]
- [[History and Snapshot Export|History-and-Snapshot-Export]]
- [[Backup, Restore, and Debug Bundles|Backup-Restore-and-Debug-Bundles]]
- [[Troubleshooting]]
