# Release wrap: v0.24.10

Prepared: December 27, 2026

Release mode: full
Previous release tag: `v0.24.9`

Checklist: [`docs/RELEASE_CHECKLIST.md`](../RELEASE_CHECKLIST.md)

Published on December 27, 2026, at 9:34 AM ET: [release](https://github.com/gcs8/truenas-jbod-ui/releases/tag/v0.24.10), tag `v0.24.10` on `6b10d9701ae60e99438532b67d96a72890118e6b`.

**Owner decision,** December 27, 2026: publish, and then update the production installation. Both are done.

Source freeze: `3170a427b671b0de614dc8f088cfb8c2f99de22a` on `main`. [#2158](https://github.com/gcs8/truenas-jbod-ui/pull/2158) set the version and collected the changelog. Its tree equals the reviewed head `6df6a4777586c12cbf339f9b4eee2e6ef42dc019`. All gates below ran on that commit. The artifact PR after it changes only docs, wiki, pictures and the demo, all outside the Docker build context. The image IDs below belong to local QA builds and are not registry digests.

Changelog coverage: pass (6 PRs)

8 PRs have merged since tag `v0.24.9`: 6 with changelog entries and two labelled `no-changelog` (#2138, which recorded the publication of v0.24.9, and #2158, the freeze).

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

- **Nothing was tried by hand on real hardware.** Nobody pressed a locate light, pulled a disk or set up an account on a real server. The restored stack only read: TrueNAS CORE, TrueNAS SCALE, one Linux server, UniFi UNVR and UNVR Pro, QuantaStor, and one ESXi host without StorCLI. It did not read ESXi with StorCLI, any BMC or Proxmox.
- **The changed locate lights (#2147) ran only against simulated BMCs.**
- **Updates, restores over a damaged History, late backups, limits and shared copies** were tried in real containers with made-up data: 240,000 readings, update from v0.24.9 and back, ten kills during a restore. No reading was lost.
- **The restored stack left four places out of History,** as v0.24.9 did: both bay groups of the ESXi host (no StorCLI), UNVR and UNVR Pro (no SSH login in the QA stack). For the two recorders, six occupied bays are therefore still marked absent in that restored History.
- **Admin in a narrow window:** while the new notice says that saving is blocked, a long address makes the page 38 pixels wider than a window of 390 pixels. Narrow windows are best effort; the fix is [#2159](https://github.com/gcs8/truenas-jbod-ui/pull/2159).
- **Red buttons on the main page turn blue on hover,** two of them, since #2155. Only the colour changes. Also fixed in #2159.
- **Host names in a bay note** stay readable in a scrubbed debug bundle, as in v0.24.9 (#2121). The redacted snapshot masks them.
- **A stopped backup scheduler whose report is missing** doesn't change the main page's health with the shipped Compose file, as in v0.24.9. Admin's Backups page says it.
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
| Scope and branch | yes | [Freeze #2158](https://github.com/gcs8/truenas-jbod-ui/pull/2158) set the application and three npm version fields to 0.24.10 and collected all changelog fragments. Only `changelog.d/README.md` is left. Coverage as above. See [release notes](RELEASE_NOTES_0.24.10.md). | Pass | |
| Python unit and syntax gates | yes | On the freeze commit, [CI Preflight](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52068145195) ran 8,384 tests on Python 3.12 and again on 3.14, OK with two skips each, with compileall, Ruff and diff hygiene. [CodeQL](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52068145138) passed. Windows QA ran all 72 portable modules: 1,567 tests, OK, 37 skipped. `dev_check.py --full` was not run as one command; its source gates ran as these CI jobs. | Pass | |
| JavaScript syntax gates | yes | The same CI run passed syntax and npm lock. Node ran 2,807 tests: 2,799 passed, 0 failed, 8 skipped. All five topology mutation jobs passed. | Pass | |
| Docker build and health gates | yes | Linux QA built `sha256:4c82431e48920f6d7a85f99224167e0937bff081f09f22ca10f5846543d10aec` from the freeze commit with that full OCI revision. It runs as 10001:10001, answered `/livez` (0.24.10) and `/healthz` with HTTP 200 and `ok` without a network, and met all eight package minimums. The exact-image Compose smoke passed, and so did both CI upgrade smokes and the container smoke. | Pass | |
| Optional-sidecar runtime matrix | yes | On that image and in the [hosted fixture run](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52066516770) on the identical tree: eight variants, five alias and five mapping cycles, one Admin setup, one disabled scheduler check, one backup cycle and two journal reads. Removal was verified. | Pass | |
| Full Playwright/browser gates | yes | CI passed 711 fixture specs and 20 Admin specs. The offline browser specs passed in every restore, the live read-only specs in the live one. A crawl of the synthetic fixtures captured 552 pictures (138 states of 15 targets, 390 to 3840 pixels wide), compared pixel by pixel with those of v0.24.9. It reported one new fault, the narrow Admin page. A second review by another model found the hover colour. Both are under Open points. Every other kind of difference has a named cause. | Pass | |
| Feature-specific live API/UI gates | yes | The restored live-read-only stack answered HTTP 200 for inventory, enclosures, storage views and Storage Fabric of eight systems, one of them a demo layout without a connection, and for the History and Admin health and status reads. All summary values equal those of v0.24.9. The whole stack logged no refused SSH channel (v0.24.9: four). Admin sent both frame headers. No light notice appeared without pressing a light, and no saved assignment exists there to try #2143. The redacted export of the real shelf contained none of 404 known serial numbers and disk IDs of all systems. The unredacted control contained 142 known values. See [Restores and deviations](#restores-and-deviations). | Pass | |
| Local release perf harnesses | yes | On a second build of the same commit (`sha256:678b6bfca1b4a1191bfe3e1556bfdad9a2b71e2deee97b79dedece3122d11ad3`) with an invented source: nine app and four History workflows, three iterations each. None was more than 25 % and more than 50 ms slower than with v0.24.9. The hosted fixture run passed both as well. | Pass | |
| Linux QA restore gate | yes | Two separate restores without outside network, each from a fresh encrypted FULL exported by the candidate: default `tar.zst` and explicit `7z`, both from version 0.24.10 with all ten groups, eight systems, 141,461 events and 5,169,755 readings, equal to the source. Both passed inspection, import, count reconciliation, restart, edit cleanup, health and browser checks. A live-read-only restore of an older `7z` from 0.22.2 passed the same and a full History pass. See [Restores and deviations](#restores-and-deviations). | Pass | |
| Restored Linux QA perf harnesses | yes | After the live History pass, nine app and four History workflows, three iterations each. See [Timing](#timing-against-v0249). | Pass | |
| Snapshot/export/offline artifact gate | yes | On the restored live-read-only stack, Auto and forced ZIP estimates matched the downloaded bytes and both size headers. Both exports opened offline in Chromium without an outside request or a page error. | Pass | |
| Docs/wiki/public-demo gate | yes | Reviewed the changes since v0.24.9 to the wiki, the changelog and the release notes. Demo rebuilt from the freeze commit, [pixel review](../PUBLIC_SCREENSHOT_REVIEW.md) passed, `validate_release_wrap.py 0.24.10 --public-demo-only` passed. | Pass | |
| Docs/wiki/public-demo publication | yes | Wiki drift verification: PASS; Repository commit: 6b10d9701ae60e99438532b67d96a72890118e6b; External wiki commit: 6eaf3fb6731779f86a21dde2dcb50d776198b803; Compared files: 28. The [manual publication run](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52123788832) succeeded on the tagged commit and checked that the [live demo](https://gcs8.github.io/truenas-jbod-ui/) has the same bytes as the tagged file. | Pass | |
| GHCR publish verification | yes | [Publish GHCR Image](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52123648925) succeeded on the tagged commit. `v0.24.10`, `0.24.10` and `latest` resolve to `ghcr.io/gcs8/truenas-jbod-ui@sha256:e3becfc7f1b87b8803a0264260a2ac70af06f01a260ada08dd96343a015845be`. Its `linux/amd64` image has OCI revision `6b10d9701ae60e99438532b67d96a72890118e6b` and version `0.24.10`. | Pass | |
| Deployment refresh/sniff tests | yes | The QA installation ran the published image first, for eight minutes without a restart or warning. Then production was updated with one restart of about 34 seconds. All containers run the published digest and none has restarted. Bays, outside access and Admin match the state before. The previous digest and a checked, protected FULL are kept as the way back. See [Production update](#production-update). | Pass | |
| Post-release reopen | yes | Development continues on `main` after `v0.24.10` on `6b10d9701ae60e99438532b67d96a72890118e6b`. The application version remains `0.24.10` until the next release. Follow-ups that need release notes use `changelog.d/` fragments, not a new `Unreleased` section. | Pass | |

## Version

v0.24.10 is a patch release. No change carries `breaking`, the History database schema is unchanged, and there are no down-migrations. The design documents reserve 0.25 for the MCP server and the SSH key library.

## Timing against v0.24.9

Average of three, on the same restored data with real systems. These systems also served the production installation at the same time.

| Measurement | v0.24.9 | v0.24.10 |
| --- | ---: | ---: |
| Full History pass over all systems (one pass) | 207 s | 249 s |
| Forced refresh of a TrueNAS CORE system | 25.6 s | 26.2 s |
| Inventory from the cache | 10 ms | 11 ms |
| Storage views from the cache | 126 ms | 118 ms |
| Main health | 17 ms | 16 ms |
| Export estimate, whole workflow | 298 ms | 270 ms |
| History health | 11 ms | 10 ms |
| History page | 21 ms | 19 ms |

The time of a full History pass swings between single passes: 207 s and 295 s in two runs of v0.24.9, 270 s in v0.24.8, with a limit of 300 s. One pass shows neither a gain nor a loss. Compare it after the update.

## Restores and deviations

- The checklist asks for exports from a running Windows installation. There is none. The candidate restored the complete retained FULL (0.24.0-rc.5) without a network and exported it twice through its own Admin. The two required restores used these files. Ryoko (maintainer agent) accepted this, as for v0.24.9.
- **The new check of the redacted export first reported one match,** and the restore gate ended with exit code 1. It was not run again; Ryoko (maintainer agent) accepted it with this explanation: the matched value was the single character `0`, which two systems report as a disk's SAS address and which every web page contains. Ryoko compared the kept export with all 405 values again: the 404 with five or more characters are not in it, with or without separators. The check now leaves out shorter values and lists their field and length.
- The first QA round stopped before the restores, because its instructions didn't cover the retired test installation on the QA host. Its image and folder were removed and the Linux gates ran again from the start. The Windows result of that round is used.
- The older archive has no runtime overrides or SAS Fabric aliases. Existing host keys were used and no new one was learned.
- No migration rehearsal with a database larger than production ran. The schema is unchanged.
- The checklist keeps the disposable QA stack until the check after the publication. It was removed before the tag, as for v0.24.9. Ryoko (maintainer agent) accepted this: a test installation in Kubernetes checks the published image instead.
- All temporary containers, networks, volumes, images and exports are gone. The three retired containers have their names back and are stopped, and the lists of the QA host match those from before the round.

## Production update

On December 27, 2026, at 10:06 AM ET, from v0.24.9 to v0.24.10, with one restart. Checked against readings from just before:

- **Way back:** a fresh encrypted FULL, verified and protected in two places, and the digest of v0.24.9.
- **Bays:** the same number on all eight systems, no bay in fault state.
- **History passes over all systems:** 98 s and 145 s, without an error. With v0.24.9: 123 s and 143 s.
- **Log of the first 70 minutes:** no error, no restart, no refused SSH channel. There is no matching count for v0.24.9 in production, so this alone doesn't prove #2139; #2134 stays open for the comparison on the appliance.
- **As before the update:** no StorCLI on the ESXi host, QuantaStor refuses one group query, and some SSH commands fail on UNVR and UNVR Pro. TrueNAS CORE can report SMART health for its NVMe disks, but the result sometimes disappeared after a slow reply (#2165). The change in #2167 keeps the last reading with its original time.

Evidence the checklist asks for. The private receipts were checked by Ryoko (maintainer agent) and stay private.

| Item | Value |
| --- | --- |
| Deployment contract | Kubernetes, not Compose: one StatefulSet with one pod, containers `ui`, `history`, `admin` and `backup-scheduler`, image pinned by digest, changed through a reviewed GitOps pull request, sync without pruning |
| Image in all four containers | `sha256:e3becfc7f1b87b8803a0264260a2ac70af06f01a260ada08dd96343a015845be`, read back from the running pod, 0 restarts, all ready |
| Digest before the update, for going back | `sha256:465db21a1b142fa3bebcaf8aac31b091859e6b5d27477a2bfef00d356107b4e3` |
| Backup receipt | Encrypted FULL in two places, 229,098,306 bytes, same SHA-256, both verified and protected |
| Rollback | Not needed and not carried out. Way back: revert the GitOps change and recreate the pod |
