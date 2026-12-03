# Public demo site

The public demo is a static, read-only copy of the enclosure UI:

- [Open the public demo](https://gcs8.github.io/truenas-jbod-ui/)

It opens without Docker, a TrueNAS account, an API key, or an SSH connection.
You can also download the page and open it directly from disk.

## What you can explore

The demo opens on a 60-bay top-loading enclosure. The next stable build adds an
offline system selector for TrueNAS CORE, TrueNAS SCALE and QuantaStor HA. Both
HA head views show the same shared shelf. You can explore saved views, slot
history, a heat-map timeline and a read-only Storage Fabric summary.

You can select slots, inspect disk and topology details, switch views, open slot
history, and scrub the heat-map timeline. The page starts with no selected bay
so you can see the full enclosure first.

![60-bay demo enclosure overview](images/public-demo-overview.png)

![Synthetic slot history panel](images/public-demo-history.png)

## Hardware layout and privacy

The project owner chose to mirror a real deployment's chassis geometry, drive
models, capacities, vdev layout and known path wiring. Every identifier, name,
serial, address and telemetry value is synthetic, including SMART readings and
history samples. The SCALE and QuantaStor chassis faces are unconfirmed, so the
demo uses built-in profiles for those views. It omits unknown pool memberships
and cable routes. The page contains no credentials, operator configuration,
history databases, logs, caches or backups.

The sample enclosure is an example for exploring the interface. It does not
claim support for a particular chassis, controller, disk, or multipath layout.

## Limitations

The demo is a snapshot, not a connected installation. It cannot refresh a
host, change mappings, run setup, operate a locator light, sync disk inventory,
or use the admin tools. Those actions require the Docker application and the
relevant live connection or optional sidecar.

## Useful links

- [[Quick Start|Quick-Start]]
- [[Visual Tour|Visual-Tour]]
- [[Demo and Offline Workflows|Demo-and-Offline-Workflows]]
- [[Live Enclosures and Storage Views|Live-Enclosures-and-Storage-Views]]
- [[Heat Map Mode|Heat-Map-Mode]]
- [[History and Snapshot Export|History-and-Snapshot-Export]]
- [[Admin UI and System Setup|Admin-UI-and-System-Setup]]
