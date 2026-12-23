# Release wrap: v0.24.8

Prepared: December 23, 2026

Release mode: full
Previous release tag: `v0.24.7`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

Published on December 23, 2026, at 1:43 AM ET: [release](https://github.com/gcs8/truenas-jbod-ui/releases/tag/v0.24.8), tag `v0.24.8` on `f2078c3650e14d1ecfbaf2df403c982a9a9d612e`. Production runs v0.24.8 since December 23, 2026, 2:52 AM ET.

**Owner decision,** December 23, 2026, 12:52 AM ET: publish with the warning about debug bundles ([release notes](RELEASE_NOTES_0.24.8.md)) and fix them in the next release. About 2:00 AM ET: update production.

Source freeze: [#2087](https://github.com/gcs8/truenas-jbod-ui/pull/2087) at `8dcb7869742fe5d36638292575955a69a04a5b1b` on `main`. Its tree `b488ff5ba4e03c2f39c08b00f42759ba0888a911` matches the reviewed PR head `0901d419`. The artifact PR after it, [#2109](https://github.com/gcs8/truenas-jbod-ui/pull/2109), changed only docs, wiki, pictures, the changelog and the demo, all outside the Docker build context. Its merge is the tagged commit. The image ID in the Docker build row belongs to a local QA build and is not the published image.

Changelog coverage: pass (50 PRs)

At the freeze, the other six of the 56 changes since v0.24.7 carry `dependencies` (#1790, #1886, #1920) or `no-changelog` (#1923, #1929, #1931).

## Open points

- **Nothing was tried by hand on real hardware.** Nobody pressed a locate light (#2062), looked at a Dell MD1280 or another shelf whose printed numbers change (#2067), pinned a certificate (#1949) or ran the stricter SCALE account check (#2023) on a real system. The restored stack only read. It read TrueNAS CORE, TrueNAS SCALE, one Linux server, UniFi UNVR and UNVR Pro, QuantaStor through its API, and one ESXi host without StorCLI. It did not read ESXi with StorCLI, any BMC or Proxmox.
- **Windows is not a full pass.** 66 of 67 modules ran: 1,526 tests, 1,495 passed, 30 skipped, 1 error. One module and one test need `fcntl` and ran only on Linux. [#2105](https://github.com/gcs8/truenas-jbod-ui/issues/2105) tracks it. Ryoko (maintainer agent) accepted this exception.
- **One full History pass took 270 s, against 190 s with v0.24.7.** It was measured once, on restored data with real systems. The cause is unknown. The same step took between 171 and 253 s in the four releases before v0.24.7. For comparison after the update: production on v0.24.7 has done 434 passes since its last start. The 37 that took longer than a minute averaged roughly 105 to 130 s, taken from the histogram. The interval is 300 s, so passes of that length would start to overrun. The first complete pass in production on v0.24.8 took 168 s. That proves nothing yet, because it came right after a restart. More passes are being timed. See [Production update](#production-update).
- **The Backups page with old catalogue rows** (#2053, #2066, #2092) and a restore over a damaged database with real data (#2010, #2097) were not covered by the restored stack. Tests with made-up data cover them.
- **The crawl pictures had one reviewer,** the agent that ran the crawl. v0.24.7 had a second, independent one.

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | [Freeze #2087](https://github.com/gcs8/truenas-jbod-ui/pull/2087) set the application and three npm version fields to 0.24.8, collected all changelog fragments and left only `changelog.d/README.md`. The merged PR list and `check_release_changelog_coverage.py v0.24.7 "## v0.24.8 - 2026-12-23"` covered 50 PRs including the freeze. See [release notes](RELEASE_NOTES_0.24.8.md). | Pass | |
| Python unit and syntax gates | yes | On the freeze, [CI Preflight](https://github.com/gcs8/truenas-jbod-ui/actions/runs/51234370573) ran 7,983 tests on Python 3.12 and again on 3.14, OK with two skips each, with compileall, Ruff and diff hygiene. [CodeQL](https://github.com/gcs8/truenas-jbod-ui/actions/runs/51234370582) passed. `dev_check.py --full` was not run as one command; its source gates ran as these CI jobs. **One exception, on Windows:** see Open points. | Pass | |
| JavaScript syntax gates | yes | The same CI run passed syntax and npm lock. Node ran 2,767 tests: 2,764 passed, 0 failed, 3 skipped. All five topology mutation jobs passed. | Pass | |
| Docker build and health gates | yes | Linux QA built `sha256:f588ec6bcf42b09ab1f657a2d21d51fdd5d05849b580d555d68f4c06875f4538` from the freeze with that full OCI revision. It runs as 10001:10001, answered `/livez` (0.24.8) and `/healthz` with HTTP 200 and `ok` without a network, and met all eight package minimums. The exact-image Compose smoke passed, and so did both CI upgrade smokes and the container smoke. | Pass | |
| Optional-sidecar runtime matrix | yes | On that image and in the [hosted fixture run](https://github.com/gcs8/truenas-jbod-ui/actions/runs/51231134201) on the identical tree: eight variants, five alias and five mapping cycles, one Admin setup, one disabled scheduler check, one backup cycle and two journal reads. Removal was verified. | Pass | |
| Full Playwright/browser gates | yes | CI passed 662 fixture specs and 19 Admin specs. The offline browser specs passed in every restore, the live read-only specs in the live one. The synthetic crawl at `4ddb546c` beside v0.24.7 covered 163 states and 552 pictures each, without an unexpected error or a lost state. The 350 visual differences belong to merged changes, except two capture effects. The pages touched by #2082, #2092 and #2097 were crawled again at `8fad03e7`: 28 states, no picture differed. The freeze differs from that commit in one line of the release notes. | Pass | |
| Feature-specific live API/UI gates | yes | The restored live-read-only stack answered HTTP 200 for inventory, enclosures, storage views and Storage Fabric of eight systems, one of them a demo layout without a connection, and for the History and Admin health and status reads. Results per system match v0.24.7, including four SSH sources marked as failed: UNVR, UNVR Pro, QuantaStor and ESXi. That mark means that at least one command failed, not that the system was unreachable. ESXi answered and only StorCLI was missing, which a warning names. Both UNVRs were read. For QuantaStor only the API is confirmed. All 11 shelves print the numbers of their layout. No light notice appeared without pressing a light. Inventory used gzip and answered 304 on a conditional read. | Pass | |
| Local release perf harnesses | yes | On the QA image with an invented source: nine app and four History workflows, three iterations each, no difference from v0.24.7 beyond the usual scatter. The hosted fixture run passed both as well. | Pass | |
| Linux QA restore gate | yes | Two separate restores without outside network, each from a fresh encrypted FULL exported by the candidate: default `tar.zst` and explicit `7z`, both from version 0.24.8 with all ten groups, eight systems, 141,461 events and 5,169,755 readings, equal to the source. Both passed inspection, import, count reconciliation, restart, edit cleanup, health and browser checks. A live-read-only restore of an older `7z` from 0.22.2 passed the same and a full History pass. See [Restores and deviations](#restores-and-deviations). | Pass | |
| Restored Linux QA perf harnesses | yes | After the live History pass, nine app and four History workflows, three iterations each. See [Timing](#timing-against-v0247). | Pass | |
| Snapshot/export/offline artifact gate | yes | On the restored live-read-only stack, Auto and forced ZIP estimates matched the downloaded bytes and both size headers. Both exports opened offline in Chromium without an outside request or a page error. | Pass | |
| Docs/wiki/public-demo gate | yes | Reviewed the changes since v0.24.7 to the wiki, `README.md`, the example config, the profile, setup and SSH guides, the changelog and the release notes. Upgrade notes were checked against both versions with made-up data. Demo rebuilt from the freeze, [pixel review](PUBLIC_SCREENSHOT_REVIEW.md) passed, `validate_release_wrap.py 0.24.8 --public-demo-only` passed. | Pass | |
| Docs/wiki/public-demo publication | yes | Wiki drift verification: PASS; Repository commit: f2078c3650e14d1ecfbaf2df403c982a9a9d612e; External wiki commit: c0389db1e5b174adc0f61a1ec784c592bb911781; Compared files: 28. The [manual publication run](https://github.com/gcs8/truenas-jbod-ui/actions/runs/51268853774) succeeded on the tagged commit. The [live demo](https://gcs8.github.io/truenas-jbod-ui/) has the same bytes as the tagged file (SHA-256 `dbfc7e2ebdfd418b50bfc4d7f093c85c6d5d2579ff583c81c35a8197ad1b994f`). | Pass | |
| GHCR publish verification | yes | [Publish GHCR Image](https://github.com/gcs8/truenas-jbod-ui/actions/runs/51268579498) succeeded on the tagged commit. `v0.24.8`, `0.24.8` and `latest` resolve to `ghcr.io/gcs8/truenas-jbod-ui@sha256:217b5b8368b230535b08a90620f135d7e49ae3c9afbc98939f59fea9ed799bc0`. Its `linux/amd64` image has OCI revision `f2078c3650e14d1ecfbaf2df403c982a9a9d612e` and version `0.24.8`. | Pass | |
| Deployment refresh/sniff tests | yes | The QA installation ran the published image first, then production was updated with one restart of 54 s. All containers run the published digest and none has restarted. Inventory, bays, saved views, History event count, Admin and outside access match the state before. The previous digest and a checked FULL are kept as the way back. See [Production update](#production-update). | Pass | |
| Post-release reopen | yes | Development continues on `main` after `v0.24.8` on `f2078c3650e14d1ecfbaf2df403c982a9a9d612e`. The application version remains `0.24.8` until the next release. Follow-ups that need release notes use `changelog.d/` fragments, not a new `Unreleased` section. | Pass | |

## Version

v0.24.8 is a patch release. The repository has no written rule for minor and patch numbers. None of the changes carries `breaking` or `enhancement`, no fragment was `added` or `breaking`, and there are no new endpoints, required settings or down-migrations. The design documents reserve 0.25 for the MCP server and the SSH key library. Earlier 0.24 patch releases also tightened setup and changed what operators see.

## Timing against v0.24.7

Average of three, on the same restored data with real systems.

| Step | v0.24.7 | v0.24.8 |
|---|---:|---:|
| Full inventory refresh | 35.2 s | 24.3 s |
| Inventory from the cache | 8.5 ms | 16.8 ms (one slow call, the fastest took 7.7 ms) |
| Saved views from the cache | 120 ms | 136 ms |
| History status | 11.3 ms | 15.9 ms |
| Export estimate | 31 ms | 34 ms |
| History overview | 18.1 ms | 15.2 ms |
| One full History pass (single measurement) | 190 s | 270 s |

## Restores and deviations

- The checklist asks for exports from a running Windows installation. There is none. The candidate restored the complete retained FULL (0.24.0-rc.5) without a network and exported it twice through its own Admin. The two required restores used these files. Ryoko (maintainer agent) accepted this.
- The QA scripts are those of v0.24.7 with new version, commit and image constants, plus the export step, two package minimums that v0.24.7 was already held to, two Admin specs that are new since #1944, and a few extra reads.
- The older archive has no runtime overrides or SAS Fabric aliases. Existing host keys were used and no new one was learned.
- No migration rehearsal with a database larger than production ran.
- Both QA machines are clean again: containers, networks, volumes, images and folders on Linux match the list from before.
- The checklist's `gh pr list --limit 1000` no longer returns every merged pull request. The missing ones are the oldest, so coverage of this release is not affected. A higher limit gave the same result.

## Production update

December 23, 2026, times in ET.

- **QA installation first:** ready at 2:32 AM, checked again six minutes later. Same counts as before, health `ok`, no warnings in its logs. It has one invented system, so it shows that the image starts and works, not how real systems behave.
- **Way back:** a fresh encrypted FULL from 2:30 AM. Both copies were read back, matched in size and SHA-256 and are protected from the clean-up. The digest of v0.24.7 is kept.
- **Restart:** one, 54 s, ready at 2:52 AM. All containers run the published digest without a container restart.
- **Compared with before:** eight configured systems, their bays, saved views, the History event count, Admin and outside access are the same. The number of readings differs, because the regular clean-up was already condensing old ones under v0.24.7.
- **Health:** one ESXi host without StorCLI is no longer reported as degraded. Two other systems still are, and so are the main UI and History overall. That was the same before the update.
- **History passes:** the first one failed after 29 s on a SMART request with a 5 s limit, and the next one worked. The same happened after the update to v0.24.7. The first complete pass took 168 s. The longer passes on v0.24.7 averaged roughly 105 to 130 s. More passes are being timed.
- **Not tried by hand:** locate lights, MD1280 numbers, certificate pinning and the SCALE setup check.
