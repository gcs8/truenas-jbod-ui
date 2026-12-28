# Roadmap

See the [releases page](https://github.com/gcs8/truenas-jbod-ui/releases) for the
latest published release. The [v0.24.11 release notes](./RELEASE_NOTES_0.24.11.md)
explain the new bay colours, fixed numbering on BMC-only systems and which
Full backups include keys. Check the rollback steps before updating. The
[v0.24.10 release notes](./archive/RELEASE_NOTES_0.24.10.md),
[v0.24.9 release notes](./RELEASE_NOTES_0.24.9.md),
[v0.24.8 release notes](./RELEASE_NOTES_0.24.8.md),
[v0.24.7 release notes](./RELEASE_NOTES_0.24.7.md),
[v0.24.6 release notes](./archive/RELEASE_NOTES_0.24.6.md),
[v0.24.5 release notes](./RELEASE_NOTES_0.24.5.md),
[v0.24.4 release notes](./archive/RELEASE_NOTES_0.24.4.md),
[v0.24.3 release notes](./archive/RELEASE_NOTES_0.24.3.md),
[v0.24.2 release notes](./archive/RELEASE_NOTES_0.24.2.md),
[v0.24.1 release notes](./archive/RELEASE_NOTES_0.24.1.md) and
[v0.24.0 release notes](./RELEASE_NOTES_0.24.0.md) cover upgrades from earlier releases.

The milestone-by-milestone history from `v0.2` through `v0.22.2`, including the
older execution plans it links, lives in
[`docs/archive/ROADMAP_HISTORY.md`](./archive/ROADMAP_HISTORY.md). Those pages
are historical records, not active scope.

## Next lane

After the `v0.24.11` tag, development continues on `main`. Work stays practical
and incremental:

- keep richer platform-native Storage Fabric enrichment in small validated
  slices
- keep weaker SAS/backplane/platform inferences visibly labeled instead of
  turning them into fake certainty

Open work is tracked in the GitHub issue list. Record changes that need release
notes in `changelog.d/`. The next release collects those fragments into
`CHANGELOG.md`; there is no separate `Unreleased` section to reopen.

## Guiding principle

Keep the app focused on:

- slot identity
- LED identify control
- physical-disk situational awareness
- practical operator workflows across a small number of validated platforms

Avoid turning it into a full storage analytics or appliance-management suite.

## Longer-term ideas

- broader chassis-profile sharing and import/export
- safer, more portable Linux SES control rules
- additional platforms only after the adapter and profile boundaries are proven
- optional richer topology visualization once the current compact context view
  stops being enough
- richer public demo fixtures once the static site proves useful
