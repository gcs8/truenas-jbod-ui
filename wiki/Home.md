# JBOD Enclosure UI Wiki

JBOD Enclosure UI runs off-box in Docker and shows physical disk placement,
slot details, pools, vdevs, and available health data. The main UI is read-oriented.
Identify LEDs are available only on supported, configured paths.

## Start here

1. Follow [[Quick Start|Quick-Start]] to run the published image.
2. Add a storage host:
   - [[TrueNAS CORE Setup|TrueNAS-CORE-Setup]]
   - [[TrueNAS SCALE Setup|TrueNAS-SCALE-Setup]]
   - [[Quantastor Setup|Quantastor-Setup]]
   - [[Generic Linux Setup|Generic-Linux-Setup]]
3. Open `http://<docker-host>:8080` and confirm that the host inventory loads.
4. Add SSH only if you need better slot mapping, SMART detail, topology data, or
   LED control.
5. When a new release is out, follow [[Upgrading]].

[[Visual Tour|Visual-Tour]] shows the interface with synthetic sample data.
[[Troubleshooting]] covers missing disks, slots, and history.

For v0.24.11, see the
[release notes](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_NOTES_0.24.11.md)
and [release wrap](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_WRAP_0.24.11.md).
Read [[Upgrading]] for changes to bay colours, BMC bay numbers and the keys
included in scheduled Full backups.
For upgrades from v0.24.9, read the
[v0.24.10 release notes](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_NOTES_0.24.10.md)
and [release wrap](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_WRAP_0.24.10.md).
For upgrades from v0.24.8, read the
[v0.24.9 release notes](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_NOTES_0.24.9.md)
and [release wrap](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_WRAP_0.24.9.md).
For upgrades from v0.24.7, read the
[v0.24.8 release notes](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_NOTES_0.24.8.md)
and [release wrap](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_WRAP_0.24.8.md).
For upgrades from v0.24.6, read the
[v0.24.7 release notes](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_NOTES_0.24.7.md)
and [release wrap](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_WRAP_0.24.7.md).
For upgrades from v0.24.5, read the
[release notes](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_NOTES_0.24.6.md)
and [release wrap](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_WRAP_0.24.6.md).
For upgrades from v0.24.4, read the
[v0.24.5 release notes](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_NOTES_0.24.5.md)
and [release wrap](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_WRAP_0.24.5.md).
For upgrades from v0.24.3, read the
[v0.24.4 release notes](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_NOTES_0.24.4.md)
and [release wrap](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_WRAP_0.24.4.md).
For upgrades from v0.24.2, read the
[v0.24.3 release notes](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_NOTES_0.24.3.md)
and [release wrap](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_WRAP_0.24.3.md).
For upgrades from v0.24.1, read the
[v0.24.2 release notes](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_NOTES_0.24.2.md)
and [release wrap](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_WRAP_0.24.2.md).
For upgrades from v0.24.0, read the
[v0.24.1 release notes](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_NOTES_0.24.1.md)
and [release wrap](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/archive/RELEASE_WRAP_0.24.1.md).
For upgrades from v0.23.x, read the
[v0.24.0 release notes](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_NOTES_0.24.0.md)
and [release wrap](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/RELEASE_WRAP_0.24.0.md).
New installations use `v0.24.10`; follow [[Quick Start|Quick-Start]] so the
Compose file and image tag stay matched.

## What runs

The main UI listens on `:8080`. Two optional sidecars use the same container
image:

- history on `:8081` for sampled metrics, events, and snapshot export
- admin on `:8082` for setup, profiles, backup and restore, and maintenance

The app connects to storage hosts from the Docker machine. The
[public demo](https://gcs8.github.io/truenas-jbod-ui/) is a static sample and
cannot connect to your systems.

See [[Architecture and Services|Architecture-and-Services]] for the service and
storage layout.

## Operator guides

- [[Live Enclosures and Storage Views|Live-Enclosures-and-Storage-Views]]
- [[Profiles and Custom Layouts|Profiles-and-Custom-Layouts]]
- [[Heat Map Mode|Heat-Map-Mode]]
- [[History and Snapshot Export|History-and-Snapshot-Export]]
- [[Admin UI and System Setup|Admin-UI-and-System-Setup]]
- [[Backup, Restore, and Debug Bundles|Backup-Restore-and-Debug-Bundles]]
- [[History Maintenance and Recovery|History-Maintenance-and-Recovery]]

## Deployment and configuration

- [[Docker and GHCR Deployment|Docker-and-GHCR-Deployment]]
- [[Advanced Configuration|Advanced-Configuration]]
- [[SSH Setup and Sudo|SSH-Setup-and-Sudo]]
- [[Operations, Logging, and Metrics|Operations-Logging-and-Metrics]]
- [[Demo and Offline Workflows|Demo-and-Offline-Workflows]]
- [[Public Demo Site|Public-Demo-Site]]
