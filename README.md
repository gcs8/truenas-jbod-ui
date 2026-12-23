<p align="center"><img src="docs/images/logo.svg" width="96" height="96" alt="JBOD enclosure with one highlighted drive sled"></p>

# TrueNAS JBOD Enclosure UI

Inspect disks in their physical slots, view storage paths and history, and light identify LEDs on supported systems.

The app runs on a separate Docker host. Nothing is installed on TrueNAS.

[Build a new installation](https://gcs8.github.io/truenas-jbod-ui/setup/) · [Open the public demo](https://gcs8.github.io/truenas-jbod-ui/)

## Screenshots

The screenshots use demo data, not a live storage system.

### Enclosure overview

![60-bay enclosure overview](docs/images/screenshots/public-demo-overview.png)

### Disk history

![Disk history panel](docs/images/screenshots/public-demo-history.png)

## What it does

- Shows disks in a physical chassis layout
- Displays model, serial number, size, temperature, health, and path details
- Switches between connected systems and enclosure views
- Saves custom slot mappings and chassis layouts
- Shows pool, controller, SAS, and multipath context when available
- Runs identify LEDs on supported systems
- Adds disk history and change events with the optional history service
- Provides setup, backup, restore, and maintenance tools in the optional admin UI
- Exposes health and Prometheus-compatible metrics endpoints

## Supported systems

The built-in profiles cover hardware that has been tested with the project:

- TrueNAS CORE and SCALE
- Generic Linux storage hosts
- VMware ESXi
- OSNexus QuantaStor
- Supermicro BMC and IPMI inventory
- UniFi UNVR and UNVR Pro

Support varies by platform. Some systems provide inventory only, while others
also provide SMART data, path details, or LED control. See the
[platform guides](wiki/Home.md) for tested hardware and setup notes.

## Quick start

You need Docker Compose, the URL of your TrueNAS system, and a TrueNAS API key.

```bash
mkdir -p /docker-local/truenas-jbod-ui && cd /docker-local/truenas-jbod-ui

curl -fsSL -o compose.yaml https://raw.githubusercontent.com/gcs8/truenas-jbod-ui/v0.24.7/docker-compose.yml

cat > .env <<'EOF'
JBOD_UI_IMAGE=ghcr.io/gcs8/truenas-jbod-ui:v0.24.7
TRUENAS_HOST=https://truenas.example.test
TRUENAS_API_KEY=replace-with-your-api-key
TRUENAS_PLATFORM=core
TRUENAS_VERIFY_SSL=false
EOF

docker compose up -d
```

Replace the example URL and API key before starting. Use `scale` instead of
`core` when connecting to TrueNAS SCALE.

Open `http://your-docker-host:8080`.

`TRUENAS_VERIFY_SSL=false` skips certificate verification so systems with a
self-signed certificate work on the first launch. After the app is working, you
can enable certificate verification by following
[Advanced configuration](wiki/Advanced-Configuration.md).

The default setup has no login. Anyone who can reach the published port can use
the controls available in that service. Do not publish the ports directly to
the Internet. Browser mutations must come from the same origin automatically.
Built-in authentication and explicit public-origin settings are optional.

See [Quick Start](wiki/Quick-Start.md) for health checks and troubleshooting.
[Using an AI agent? Start here](docs/AGENT_INSTALL.md). That guide explains how to verify the source commit and image digest.

## Update

Change `JBOD_UI_IMAGE` in the existing `.env` to the target release tag or
immutable digest, then run `docker compose pull` and `docker compose up -d`.
Keep your existing Compose files, including the same ordered `-f` overlays.
Compose reads `COMPOSE_PROFILES` from `.env` unless the shell sets it.

See the [update and rollback steps](wiki/Quick-Start.md#update). Optional
hardening is separate from an image update; retain any hardening already chosen.

## Optional services

The main UI works by itself. For charts and saved disk events, set
`COMPOSE_PROFILES=history` in `.env`. For guided setup, backups and restore
alongside history, use `COMPOSE_PROFILES=history,admin`. In either case run:

```bash
docker compose config --services
docker compose pull && docker compose up -d
```

List `admin` only if you want each `up` to start it. For an occasional setup
session, leave it out and run `docker compose up -d enclosure-admin` by name.
Admin keeps running until you stop it and has no login by default. To make it
stop by itself, set `ADMIN_AUTO_STOP_SECONDS` in `.env`, for example `3600`.
Leave `backup` out for a host timer that runs the one-shot worker by name.

The v0.24.7 Compose file and image include the backup scheduler and the admin
Backups page. The [`backup-scheduler` profile](wiki/Backup-Restore-and-Debug-Bundles.md#automatic-backup-archive-and-remote-targets)
is off by default; add `backup-scheduler` to `COMPOSE_PROFILES` in `.env`. It creates encrypted config
backups after changes and scheduled full backups only after you enable those two classes in the backup policy; it can then copy them to filesystem,
FTP/FTPS, SFTP, SMB, NFS, or S3. The admin
[Backups page](wiki/Backup-Restore-and-Debug-Bundles.md#editing-from-the-admin-backups-page)
can run and manage backups. A restore inspects the exact archive and asks for
confirmation before import. Local and remote retention are configured independently.
New full backups use encrypted `tar.zst` by default, and existing `.7z` backups remain readable.

- Add [`docker-compose.backup-nfs.yml`](wiki/Backup-Restore-and-Debug-Bundles.md#nfs-targets) only for NFS targets.
- Add [`docker-compose.history-bind.yml`](wiki/Upgrading.md#history) when a v0.22.2 deployment publishes history on a non-loopback address during an image-only update.

Default ports are Main UI `8080`, history service `8081`, and admin UI `8082`.

## Documentation

- [Quick Start](wiki/Quick-Start.md)
- [Docker deployment](wiki/Docker-and-GHCR-Deployment.md)
- [TrueNAS CORE setup](wiki/TrueNAS-CORE-Setup.md)
- [TrueNAS SCALE setup](wiki/TrueNAS-SCALE-Setup.md)
- [SSH setup](wiki/SSH-Setup-and-Sudo.md)
- [Admin UI](wiki/Admin-UI-and-System-Setup.md)
- [Backup, restore, and debug bundles](wiki/Backup-Restore-and-Debug-Bundles.md)
- [Upgrading](wiki/Upgrading.md)
- [Troubleshooting](wiki/Troubleshooting.md)
- [All documentation](wiki/Home.md)

## Current limits

- Hardware outside the tested profiles may need a custom layout.
- ESXi integration is read-only.
- The IPMI path is focused on tested Supermicro systems.
- Full ESXi drive details require StorCLI on the host.

## License

MIT. See [LICENSE](LICENSE).