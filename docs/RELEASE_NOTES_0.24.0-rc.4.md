# Release Notes - v0.24.0-rc.4

v0.24.0-rc.4 is a testing release candidate, not v0.24.0 final.

## Since v0.24.0-rc.3

- Snapshot export estimates size without waiting for fresh per-disk SMART reads and identifies unread SMART data. The estimate and download use the same fallback layout if an appliance read fails. The dialog explains when it used older or incomplete inventory and shows when that inventory was read. If no usable inventory is available, it explains why instead of retrying indefinitely. The download still checks its exact size.
- Storage Fabric Topology groups repeated unread wiring and disk-path checks without hiding individual findings. Expand a group to see the affected bays. The expander inspector uses the same local time format as the page, and bay port marks scale with the controllers wired to each board.
- History retries a briefly busy inventory read and skips negative SMART power-on readings. Single-file imports check table counts and the 20-million-row limit before replacing history. Catalog and journal publication can recover from an interrupted write.
- SSH command timeouts and SMART failures keep their failure categories. ESXi keeps unlisted bays unknown when StorCLI coverage disagrees. Backup downloads report a short transfer instead of accepting incomplete data.
- The Docker base includes the Debian zlib update. This candidate also updates boto3 and adds test coverage for route authorization, crawler cleanup, and accidental test removal.

See `CHANGELOG.md` for the full list and upgrade notes.

## Since v0.23.0

The v0.24.0 line adds immutable-image update and rollback tooling, encrypted FULL backup and restore paths, segmented-history integrity and index-build safeguards, and read-only collection and identity checks. Storage Fabric gains CORE expander PHY counters and path evidence. Shelf and saved-view identity, refresh handling, heat-map readability, accessibility and state-chip placement have been refined through the beta series. Read all intervening upgrade notes in `CHANGELOG.md` before updating from stable.

## Before you test it

Use the immutable-image update helper and preserve your operator overrides. Reload any Admin or Storage Fabric tabs left open during the upgrade. An unread wiring or disk-path measurement is not a pass or a zero, and an approximate export estimate is not the final download size.

The intended image tags are `v0.24.0-rc.4`, `0.24.0-rc.4` and `dev`. This prerelease does not update `latest` or prompt users on the stable in-app update channel. Public demo rebuilding waits for stable.

## Qualification

This is a full release-candidate qualification. No narrow-beta deferrals apply. See `docs/RELEASE_WRAP_0.24.0-rc.4.md` for results. Source preparation is not publication or deployment approval.
