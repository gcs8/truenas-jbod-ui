# Release Notes - v0.24.0-rc.5

v0.24.0-rc.5 is a release candidate for testing, not v0.24.0 final.

## Since v0.24.0-rc.4

- When the first appliance read fails, inventory reports the source as unavailable with a reason instead of showing an empty system. History continues collecting healthy systems. Ordinary reads share the failure for one source-cache window; a manual refresh can retry sooner.
- The grid gives cold SMART batches up to 60 seconds and retries a timed-out batch once if the view is still current. Individual bay reads keep their 15-second deadline.
- Admin stays usable while orphaned History is counted. The list updates when counting finishes, and purge still requires an exact preview.
- Storage Fabric Topology keeps the trace and pin band visible in Fit and Actual size without covering the first row. Images built from a restrictive checkout now keep the shipped files readable, including those needed by the backup scheduler. Runtime data and secret permissions do not change.

## Since v0.23.0

The v0.24.0 line adds immutable-image updates and rollback, encrypted FULL backup and restore, and segmented History with additional integrity and index-build safeguards. Storage Fabric adds CORE expander PHY counters and disk-path evidence. The beta series also improves shelf and saved-view identity, refresh handling, heat maps, and accessibility. Review the intervening upgrade notes in `CHANGELOG.md` before updating from stable.

## Before you test it

Use the immutable-image update helper and preserve operator overrides. No new configuration keys or backup migration are required when updating from rc.4. Reload open Admin and Storage Fabric tabs after upgrading.

The intended image tags are `v0.24.0-rc.5`, `0.24.0-rc.5` and `dev`. This prerelease does not update `latest` or prompt users on the stable in-app update channel. The public demo rebuild waits for a stable release.

See `docs/RELEASE_WRAP_0.24.0-rc.5.md` for qualification results.
