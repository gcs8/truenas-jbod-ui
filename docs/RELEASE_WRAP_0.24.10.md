# Release wrap: v0.24.10

Prepared: December 27, 2026 (draft)

Release mode: full
Previous release tag: `v0.24.9`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

Status: **Draft release preparation only.** Prepared on branch `release/v0.24.10-prep` from `main` at `683a241b888f31e5d5581ee24395f97e4467205a`. The version bump and changelog collection are part of this freeze. Public demo rebuild, screenshots, QA host runs, tag, GHCR publication, and production deployment have not run yet.

Changelog coverage: pass (6 PRs)

On `main` at `683a241b888f31e5d5581ee24395f97e4467205a`, 7 PRs have merged since tag `v0.24.9` (`b1a1846a5c372bee4165935cf442a031712be3a5`): 6 code PRs with changelog fragments and 1 v0.24.9 publication closeout PR labelled `no-changelog` (#2138). `check_release_changelog_coverage.py` passed against the `## v0.24.10 - 2026-12-27` section.

## Scope (6 merged code PRs, carrying 10 bundled PRs)

All 6 non-closeout PRs on `main` since `v0.24.9` (plus #2138, `no-changelog`, which recorded v0.24.9 publication and pinned new installs to v0.24.9):

- **Shared copies and account setup:** #2149 (shared identifier search for redacted snapshots and debug bundles, ESXi/StorCLI/replaced-disk/QuantaStor node scrubbing, layout-safe snapshot redaction, saved SSH command and host/user/path scrubbing in debug bundles; also carries #2156, installing Linux and QuantaStor SSH keys as the service account with protected missing-home creation and root-owned file backup).
- **Backup health, shelf recovery, and Admin guards:** #2153, bundling four reviewed PRs:
  - #2140 (remove unfinished files from killed full backups once a day old).
  - #2142 (report late nightly full backups after two missed runs, failed one-shot full backups, missing backup reports by name, and no usable backup with History; recover schedules after clock jumps).
  - #2148 (warn on load when Admin cannot save at the opened host, block deleting `.env` systems with location notice, keep deleted last systems deleted).
  - #2150 (bring shelf pages and bookmarks back on their own after a host outage without dropping known shelves on partial reads).
- **Dialogs, Admin framing, BMC lights, request limits, and segmented restore:** #2155, bundling five reviewed PRs:
  - #2141 (preselect **Cancel** on risky dialogs, confirm container stop/restart with impact text, name actual backup contents, show disabled danger buttons as disabled).
  - #2145 (restore segmented History directly over a damaged database while keeping `*.damaged-before-restore-*` files and logs).
  - #2146 (refuse embedding Admin with `frame-ancestors 'none'` and `X-Frame-Options: DENY`; normalize host spelling in QuantaStor **Load nodes**).
  - #2147 (ask the BMC where a bay is before turning on a locate light, refuse if uncertain, always allow turning off).
  - #2151 (refuse oversized main UI requests and bay-assignment imports naming the limit, allow exporting shelves with hundreds of bays, handle unusual History row IDs).
- **Embedded main page:** #2157 (use the browser's own confirmation dialog when the main UI is embedded in a frame).
- **Hand-assigned bays:** #2143 (warn when a saved bay assignment disagrees with the shelf, and replace duplicates only when the bay clearly identifies a different disk shown nowhere else on the shelf).
- **QuantaStor SSH reads:** #2139 (wait for closing SSH command channels before starting more reads, run six parallel channels instead of eight, set `TCP_NODELAY`).

## Open points

- **Nothing was tried by hand on real hardware yet.** Locate lights, BMC, pulling a disk, account setup on a real server, ESXi with StorCLI, and Proxmox have not been exercised on real hardware in v0.24.10.
- **First two-digit patch version (`0.24.10` vs `0.24.9`):** checked across update status (v0.24.9 and v0.24.10), backup version guards (v0.24.9 and v0.24.10), release wrap validator, public docs install-pin check, changelog tooling, GHCR workflow, and published image scan. All use integer-tuple comparisons or multi-digit patterns.
- **User-facing open issues on GitHub** (checked December 27, 2026):
  - Health colours on bays: in rare cases a bay can look healthier than its SMART result, so open the disk's SMART details ([#1960](https://github.com/gcs8/truenas-jbod-ui/issues/1960)).
  - Storage Fabric page misses rename lockout, SMART timeout handling, and busy retry ([#1950](https://github.com/gcs8/truenas-jbod-ui/issues/1950)), and Connections omits a shelf reached by two HBAs on SCALE ([#1951](https://github.com/gcs8/truenas-jbod-ui/issues/1951)).
  - Rare debug-bundle scrubbing edge cases remaining after #2110 and #2149 ([#2121](https://github.com/gcs8/truenas-jbod-ui/issues/2121)).
  - Interrupted segmented-History restore still needs the server recovery command rather than an Admin button ([#2106](https://github.com/gcs8/truenas-jbod-ui/issues/2106)).
  - A file mounted on its own, such as `config.yaml`, cannot be replaced by a restore; Admin refuses and names the folder ([#2107](https://github.com/gcs8/truenas-jbod-ui/issues/2107)).
  - No UI button yet to clear a remembered failed disk by hand, such as after a shelf is permanently removed ([#2104](https://github.com/gcs8/truenas-jbod-ui/issues/2104), [#2071](https://github.com/gcs8/truenas-jbod-ui/issues/2071)).
  - Copying a deleted layout in Admin saves with another bay order ([#2093](https://github.com/gcs8/truenas-jbod-ui/issues/2093)).
  - No locate-light notice on Supermicro BMC when TrueNAS and the shelf disagree on a bay ([#2078](https://github.com/gcs8/truenas-jbod-ui/issues/2078)).
  - Scheduled full backups do not yet include SSH keys and TLS certificates ([#1966](https://github.com/gcs8/truenas-jbod-ui/issues/1966)).
  - Disk history stops following a disk when its pool or platform changes ([#2052](https://github.com/gcs8/truenas-jbod-ui/issues/2052)).

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | Draft freeze on `release/v0.24.10-prep` from `main` at `683a241b888f31e5d5581ee24395f97e4467205a` with version bumped to 0.24.10 and fragments collected; pending final CI, peer review, and merge into `main`. | Blocked | |
| Python unit and syntax gates | yes | Pending full CI preflight (3.12 and 3.14), CodeQL, and Windows portable run on the merged freeze commit. | Blocked | |
| JavaScript syntax gates | yes | Pending full CI JS syntax, npm lock, Node unit tests, and topology mutation checks on the merged freeze commit. | Blocked | |
| Docker build and health gates | yes | Pending Linux QA build from the freeze commit, OCI revision check, package minimum checks, `/livez`/`/healthz`, and CI upgrade smokes. | Blocked | |
| Optional-sidecar runtime matrix | yes | Pending Linux QA eight-variant Compose runtime matrix and hosted disposable fixture run on the freeze commit. | Blocked | |
| Full Playwright/browser gates | yes | Pending CI fixture/Admin browser specs, restored offline/live-read-only browser specs, and synthetic UI coverage crawl with pixel diff against v0.24.9. | Blocked | |
| Feature-specific live API/UI gates | yes | Pending live-read-only restored stack checks on the freeze commit, including v0.24.10 backup health, shelf recovery, hand-assigned bay warnings, and QuantaStor SSH reads. | Blocked | |
| Local release perf harnesses | yes | Pending local QA app and History perf harness runs (three iterations each) on the freeze image. | Blocked | |
| Linux QA restore gate | yes | Pending separate default `tar.zst` and explicit `7z` encrypted FULL restore receipts on the Linux QA host without outside network, plus live-read-only restore check. | Blocked | |
| Restored Linux QA perf harnesses | yes | Pending restored Linux QA app and History perf harness runs after live History collection settles. | Blocked | |
| Snapshot/export/offline artifact gate | yes | Pending Auto and forced ZIP snapshot export estimate, download, and offline Chromium smoke on the restored Linux QA stack. | Blocked | |
| Docs/wiki/public-demo gate | yes | Draft notes, wrap, wiki, and changelog collected; pending public demo rebuild from the merged freeze commit, pinned screenshot capture, pixel review, and strict `--public-demo-only` pass. | Blocked | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki, public demo | Blocked | |
| GHCR publish verification | yes | Pending tag `v0.24.10`, GitHub release creation, and `Publish GHCR Image` digest convergence for `v0.24.10`, `0.24.10`, and `latest`. | Blocked | |
| Deployment refresh/sniff tests | yes | Pending GHCR publication, QA deployment update, fresh encrypted FULL rollback backup, and authorized production rollout. | Blocked | |
| Post-release reopen | yes | Pending post-publish closeout PR updating first-install pins to `v0.24.10` and completing final wrap validation. | Blocked | |

## Version

v0.24.10 is a patch release. No change carries `breaking`, the History database schema is unchanged, and there are no down-migrations. The design documents reserve 0.25 for the MCP server and the SSH key library.
