# Quick start

This guide installs the published Docker image for one TrueNAS CORE or SCALE
system. Nothing is installed on TrueNAS.

For a new install, the [setup builder](https://gcs8.github.io/truenas-jbod-ui/setup/) creates the files and gives you the commands to run. Use the manual steps below if you prefer.

## What you need

- Docker with Docker Compose on a Linux host. Windows, including Docker
  Desktop, is best-effort: CI does not run the app or its tests there.
- `curl`
- A folder you can write to, or `sudo` access to create one
- Outbound HTTPS access to GitHub and GHCR
- Network and firewall access from the Docker host to TrueNAS
- A TrueNAS API key

## 1. Create the app folder

The examples use `/docker-local/truenas-jbod-ui`. You may use another folder.

```bash
sudo mkdir -p /docker-local/truenas-jbod-ui
sudo chown "$USER":"$USER" /docker-local/truenas-jbod-ui
cd /docker-local/truenas-jbod-ui
```

## 2. Download the Compose file

```bash
curl -fsSL \
  -o compose.yaml \
  https://raw.githubusercontent.com/gcs8/truenas-jbod-ui/v0.24.11/docker-compose.yml
```

For immutable pins, follow the [source commit and image digest checks](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/AGENT_INSTALL.md#2-check-docker-resolve-the-release-and-prepare-the-files).

## 3. Add your TrueNAS connection

Create `.env` with the URL and API key for your system:

```bash
cat > .env <<'EOF'
JBOD_UI_IMAGE=ghcr.io/gcs8/truenas-jbod-ui:v0.24.11
# COMPOSE_PROFILES=history
TRUENAS_HOST=https://truenas.example.test
TRUENAS_API_KEY=replace-with-your-api-key
TRUENAS_PLATFORM=core
TRUENAS_VERIFY_SSL=false
EOF
```

Change the example URL and API key. Use `scale` instead of `core` when
connecting to TrueNAS SCALE.

The first-run setting above accepts a self-signed appliance certificate. Once
the app is working, you can turn on certificate verification by following
[[Advanced Configuration|Advanced-Configuration]].

## 4. Start the app

```bash
docker compose pull
docker compose up -d
```

Open:

```text
http://your-docker-host:8080
```

Check that the service is running:

```bash
curl http://your-docker-host:8080/livez
```

The response should include `"status":"ok"`.

## Confirm the default startup

The default setup has no login. Anyone who can reach port `8080` can use the
controls shown in the main UI. The optional admin UI works the same way on port
`8082`.

Get the basic API-only startup working before adding optional security or
enrichment settings. Do not publish these ports directly to the Internet.

## Harden access after startup

Choose the controls that fit your environment after the first successful load:

- Enable Basic authentication and set exact browser origins.
- Put the app behind an HTTPS reverse proxy or use an encrypted network path.
- Restrict port reachability with firewall rules or network segmentation.
- Import the appliance CA and enable certificate verification.
- Add SSH only when you want inventory enrichment or enabled hardware controls.

Network location is not authentication. Anyone who can reach an app port can
use the controls enabled on that port unless authentication is configured. See
[[Advanced Configuration|Advanced-Configuration]] and
[[SSH Setup and Sudo|SSH-Setup-and-Sudo]] for the opt-in steps.

## Optional history

The app works without history. For charts and saved disk events, uncomment
`COMPOSE_PROFILES=history` in `.env`, then run:

```bash
docker compose pull
docker compose up -d
```

A shell `COMPOSE_PROFILES` setting takes precedence over `.env`. Run `unset COMPOSE_PROFILES`
to use the file, then `docker compose config --services` to check the selection.
History listens on `127.0.0.1:8081` by default. Future updates use the same `.env`.

## Optional admin UI

For guided setup, custom profiles, backup and restore, or container controls,
add `admin` to the comma-separated list in `.env` (for example,
`COMPOSE_PROFILES=history,admin`). For a one-time session, leave `admin`
out and start the named service:

```bash
docker compose pull enclosure-admin
docker compose up -d enclosure-admin
```

Open (use the host's IP address or `localhost`, or list a hostname in `ADMIN_ALLOWED_HOSTS` in `.env` so Admin accepts saves):

```text
http://<docker-host-ip>:8082
```

The admin UI has no login by default: anyone who can reach port `8082` can use
it while it runs. It keeps running until you run
`docker compose stop enclosure-admin`. To make it stop by itself, set
`ADMIN_AUTO_STOP_SECONDS` in `.env`, for example `3600` for one hour. For a
sign-in, see
[[Admin UI and System Setup|Admin-UI-and-System-Setup#optional-authentication]].
Compose files up to v0.24.8 stop it after an hour unless you set `0`.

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
For rollback to a compatible predecessor, set `JBOD_UI_IMAGE` back to its
recorded tag or digest and run the same pull and up commands with the same
Compose files and profiles. Image rollback does not restore durable data.
Review release compatibility notes and keep a verified backup before updating.

## Stop or remove the containers

To turn off just one component, stop it first (for example,
`docker compose stop enclosure-history`), then remove its name from the list.
Editing the list alone does not stop a running container.

To stop the whole project, run the command below from the deployment folder
with the same project name and Compose files used at startup. The wildcard
includes services started by name, such as a one-time admin session, even if
`.env` does not list them. It applies only to this command. It removes the
project's service containers without deleting saved data:

```bash
COMPOSE_PROFILES='*' docker compose down
```

Remove the app folder only when you also want to delete its configuration,
history, mappings, and backups.

## Next steps

Using an AI agent? [[Start here|Install-with-an-AI-agent]].

- [[TrueNAS CORE Setup|TrueNAS-CORE-Setup]]
- [[TrueNAS SCALE Setup|TrueNAS-SCALE-Setup]]
- [[SSH Setup and Sudo|SSH-Setup-and-Sudo]]
- [[Admin UI and System Setup|Admin-UI-and-System-Setup]]
- [[Docker and GHCR Deployment|Docker-and-GHCR-Deployment]]
- [[Troubleshooting|Troubleshooting]]