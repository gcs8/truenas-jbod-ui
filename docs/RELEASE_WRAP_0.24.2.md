# Release wrap: v0.24.2

Published: pending

Release mode: full
Previous release tag: `v0.24.1`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

Source freeze: [#1774](https://github.com/gcs8/truenas-jbod-ui/pull/1774) at `d4d0a16c0ba17e47ce4a312570d720b6afa3ecb7`. The first freeze, [#1768](https://github.com/gcs8/truenas-jbod-ui/pull/1768) at `f4b51835d8ff931aedd2c47540235fb1ade2d04d`, was withdrawn before tagging; see [Late additions and requalification](#late-additions-and-requalification). Public demo, screenshots and this wrap: [#1775](https://github.com/gcs8/truenas-jbod-ui/pull/1775), which changes only `public-demo/`, the checked-in screenshots, their manifest and review, the release links in `wiki/Home.md`, and this file. No Docker build input changed after `d4d0a16c`. Every image gate below stands on the image built from it, except the three-iteration local release perf harness described in the next section.

Changelog coverage: pass (33 PRs)

The v0.24.2 section names 34 pull requests; #1774 carries `no-changelog` and names itself under Docs, so the coverage gate requires 33.

## Late additions and requalification

The live-read-only restore of the first candidate showed TrueNAS CORE Storage Fabric controller reads (`mprutil`) failing intermittently over SSH; the CORE system reported its SSH source as failed. v0.24.1 against the same system had no such failures. #1720 had let one planned SSH session run up to four commands at once, and FreeBSD's SAS controller driver accepts one controller passthrough request at a time. #1772 runs those reads one at a time on each session; #1774 folded it into this release. Overlap between separate sessions to one host predates this release and is tracked in #1773.

Between the two freezes only `app/services/ssh_probe.py`, `tests/test_ssh_probe.py`, `CHANGELOG.md` and `docs/RELEASE_NOTES_0.24.2.md` changed. Every gate below was rerun on `d4d0a16c` and its image, with two exceptions. The three-iteration local release perf harness stands on the first candidate (`f4b51835`, image `sha256:c282d95c…f669`); its synthetic fixture does not run CORE controller reads, and the runtime matrix and the restored stack on the new image reran both harnesses. The advisory hosted release fixture run stands on the #1772 head, whose Docker build inputs match `d4d0a16c`.

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | Stable patch from `main`. #1768 bumped `app/__init__.py`, `package.json` and `package-lock.json` to 0.24.2 and collected 31 fragments with `scripts/changelog_fragments.py collect`; #1774 moved the #1772 fragment into the section by hand, because `collect` refuses an existing release section, and updated the matching highlights in the changelog and release notes. Earlier release sections are byte-identical. `check_release_changelog_coverage.py v0.24.1 "## v0.24.2 - 2026-12-11"` with the merged pull request list passed for 33 PRs. Refs #1767, #1768, #1772, #1774. | Pass | |
| Python unit and syntax gates | yes | [CI Preflight on `d4d0a16c`](https://github.com/gcs8/truenas-jbod-ui/actions/runs/48867865200): [Python 3.12](https://github.com/gcs8/truenas-jbod-ui/actions/runs/48867865200/job/150314826727) and [Python 3.14](https://github.com/gcs8/truenas-jbod-ui/actions/runs/48867865200/job/150314827749) compile and unittest jobs and all eight unittest shards passed. Its first attempt failed only in the image-only upgrade smoke, when Docker Hub returned HTTP 500 for a registry token; the rerun of that job passed. [CodeQL on `d4d0a16c`](https://github.com/gcs8/truenas-jbod-ui/actions/runs/48867865372) passed. Local full gate: Pass with one environment-only meter deviation, detailed below. Windows portable suite: Pass, detailed below. | Pass | |
| JavaScript syntax gates | yes | CI Preflight passed JavaScript syntax and npm lock checks on `d4d0a16c`. The local full gate ran 2,699 JavaScript unit tests: 2,691 passed, 8 skipped, 0 failed. | Pass | |
| Docker build and health gates | yes | Production container smoke, image-only upgrade smoke and hardened/interrupted/segmented upgrade smoke passed in CI Preflight on `d4d0a16c`. A separate local build from `d4d0a16c` produced `sha256:7c58973d6cfecdfafc91542d84b83625fdfdae3c3f704e66eebcb8faa9583311` with OCI revision `d4d0a16c`. In two network-disabled containers, both removed afterwards, the image reported version 0.24.2 and ran as 10001:10001, and returned 200 from `/livez` and `/healthz`. Installed Debian packages met every floor: `openssl`, `libssl3t64` and `openssl-provider-legacy` `3.5.10-1~deb13u1`, `libzstd1` `1.5.7+dfsg-1+deb13u1`, `libc6` and `libc-bin` `2.41-12+deb13u6`. Refs #1723, #1764. | Pass | |
| Optional-sidecar runtime matrix | yes | The [hosted release fixture run](https://github.com/gcs8/truenas-jbod-ui/actions/runs/48862363747) passed on the #1772 head, whose tree differs from `d4d0a16c` only in `CHANGELOG.md`, the release notes and the folded fragment. The local digest-pinned matrix on the candidate image passed all eight variants (`compose_runtime_matrix=ok variants=8 ui_alias_cycles=5 ui_mapping_cycles=5 admin_setup_cycles=1 scheduler_disabled_cycles=1 scheduler_backup_cycles=1 ui_journal_read_cycles=2`) and its release fixture checks (`release_fixture_checks=ok offline_browser=pass app_perf=pass history_perf=pass`). Its runtime and Compose resources were verified absent. | Pass | |
| Full Playwright/browser gates | yes | All four fixture browser legs and the admin clean-room browser job passed in CI Preflight on `d4d0a16c`. On the candidate image, the restored offline browser checks passed on the default `tar.zst`, explicit `7z` and live-read-only restores: 17 passed and one skipped each. The two offline legs used the same reviewed copies of `qa/private-restore.spec.js` and `qa/admin-operations.spec.js` as v0.24.1, which replace the live inventory assertion with the egress-blocked contract (an authenticated `503` with a bounded `Retry-After`). The live-read-only smoke ran the checked-in specs and passed 16 tests, skipping the same two conditional checks as v0.24.1 (History refresh action without a History URL; auto-refresh timing with UI perf timing disabled). | Pass | |
| Feature-specific live API/UI gates | yes | On the restored live-read-only stack, a read-only API readback of all eight configured systems (CORE, SCALE, Linux, QuantaStor, ESXi) returned 200 for every inventory, enclosure, storage-view and Storage Fabric read; History status, overview and health and Admin runtime, state and health answered 200 (`FEATURE_SUMMARY systems=8 platforms=core,esxi,linux,quantastor,scale failures=0`). The CORE and SCALE systems read both API and SSH sources, with no controller read failures. Per-system source results matched the v0.24.1 qualification against the same restored configuration exactly: four systems (two Linux, QuantaStor and ESXi) reported their SSH source failed, as they did then. QuantaStor still read its API source; the two Linux systems and ESXi had no working source in the QA environment, and their reads still answered 200 without inventory from those sources. For #1736, a gzip inventory read returned `Content-Encoding: gzip` with a weak ETag, and a repeat with `If-None-Match` returned 304 with the same ETag. The authenticated SSH action and admin response projection (#1767) is covered by synthetic handler tests; no live write or LED action ran. No live deployment was changed. | Pass | |
| Local release perf harnesses | yes | On a disposable synthetic-fixture stack running the first candidate image (`f4b51835`, `sha256:c282d95c…f669`), the application harness ran nine workflows and the History harness ran four, three iterations each, with exit 0. The UI inventory read returned 200 and the History collector finished a clean cycle before timing; collector background failures stayed at 0. The fixture does not run CORE controller reads; the matrix on the final image reran one iteration of both harnesses. CSV, JSON and Markdown trails were retained privately. | Pass | |
| Linux QA restore gate | yes | Candidate image `sha256:7c58973d…3311` from `d4d0a16c`. Default encrypted archive: observed packaging `tar.zst`, export source `0.24.0-rc.5`, schema 2, 18 members, eight systems; import, two-container restart survival and aggregate count match passed; offline browser 17 passed, 1 skipped. Explicit encrypted archive: observed packaging `7z`, export source `0.24.0-rc.5`, schema 2, 18 members, eight systems; same results. A live-read-only restore of a `0.22.2` `7z` backup also passed import, restart survival, count reconciliation, live History collection and the live smoke. Host keys were seeded from existing pins and none was learned. Each receipt is retained privately; cleanup was verified. | Pass | |
| Restored Linux QA perf harnesses | yes | On the restored live-read-only stack, after the History collector pass, the application harness and then the History harness each ran three iterations, serially, with the `release-candidate-linux-qa-restore` and `release-candidate-history-linux-qa-restore` labels at commit `d4d0a16`. CSV, JSON and Markdown trails were retained privately. | Pass | |
| Snapshot/export/offline artifact gate | yes | Against the restored live-read-only UI, a redacted snapshot estimate matched the downloaded bytes and both size headers for Auto and for forced ZIP packaging. Both exported HTML files opened offline in Chromium with no external request and no page error. | Pass | |
| Docs/wiki/public-demo gate | yes | #1768 changed `CHANGELOG.md`, `docs/RELEASE_NOTES_0.24.2.md`, `docs/ROADMAP.md` and `wiki/Upgrading.md`; #1774 changed `CHANGELOG.md` and the release notes; #1766 changed `wiki/Troubleshooting.md`; #1775 points `wiki/Home.md` at the v0.24.2 notes and wrap. `check_public_docs.py`, `test_public_doc_privacy` and `test_public_docs_contract` passed. `public-demo/index.html` was rebuilt from `d4d0a16c` (artifact SHA-256 `7947c61afb547b654e4b9ce2ffe163237b31091b44ad749b11240409836723f2`). `tests.test_public_demo_fixture` and `tests.test_public_demo_deterministic` passed 63 tests; `build_public_demo.py --check`, `check_public_demo_artifact.py --require-current`, `check_public_screenshots.py` and `validate_release_wrap.py 0.24.2 --public-demo-only` passed; `qa/public-demo.spec.js` passed 12 of 12 against the rebuilt artifact. The [pinned recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/48867972379) reproduced both PNGs byte for byte across two captures, matching the images that [passed review](PUBLIC_SCREENSHOT_REVIEW.md). The 60-bay Connections mini map clipping in the overview (#1770) is identical in v0.24.1 and is not a regression. | Pass | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki, public demo | Blocked | |
| GHCR publish verification | yes | Pending GitHub release and `Publish GHCR Image` run. | Blocked | |
| Deployment refresh/sniff tests | yes | Pending GHCR publication. | Blocked | |
| Post-release reopen | yes | Pending deployment evidence. | Blocked | |

### Local full-suite deviation

Linux `dev_check --full` at `d4d0a16c` under CPython 3.12.3 ran 7,703 Python tests and exited `1` with nine skips and one failure. As in v0.24.1, the only failure was the StorCLI virtual-drive meter: 216 traced Python lines instead of 214. Both tests in that class passed inside the network-disabled candidate image under CPython 3.12.16. Every other wrapper check passed except the optional Prometheus rule gate, skipped because `promtool` is not installed locally; CI runs it. This is an accepted test portability deviation, not a native full-suite success. Refs #1679.

### Windows scope

On a clean checkout at `d4d0a16c`, the 66-module Windows portable selection (`WINDOWS_PORTABLE_TEST_MODULES` in `scripts/dev_check.py`) under CPython 3.12.14 ran 1,510 tests with 30 skips and no failures; exit `0`. The excluded categories, each with its reason in `scripts/dev_check.py`, are: the `fcntl`-dependent history/backup import graph, POSIX filesystem and identity semantics, Windows event-loop timing, Bash syntax tooling, Topology mutation runner self-tests, and the Linux singleton runner trial. Named skips:

- `test_history_released_schema_upgrades` (7): history migration locking requires POSIX `flock`.
- `test_tls_trust` (5): Admin startup requires POSIX `flock` for segmented history migration.
- `test_public_docs_contract` (5): Compose unavailable (1); literal staging requires POSIX descriptor semantics (1); recipe stubs require POSIX executable semantics (2); source ownership requires POSIX `os.geteuid` (1).
- `test_system_setup_api_dialect` (3) and `test_startup_config` (2): POSIX file modes.
- `test_ipmi_duplicate_bays` (2): persisting a mapping requires POSIX descriptor modes.
- `test_changelog_fragments` (1): `CHANGELOG.md` has no Unreleased section.
- `test_logging_config` (1): process timezone switching requires `time.tzset`.
- `test_prometheus_alert_rules` (1): `promtool` unavailable.
- `test_ci_browser_legs` (1): runs the step's shell command with Bash.
- `test_unittest_identities` (1): requires a POSIX workflow shell.
- `test_unittest_shards` (1): full discovery imports POSIX-only modules excluded from the portable suite.

An earlier run at `f4b51835` under CPython 3.13.9 reported four errors in `tests.test_ipmi_duplicate_bays`. Those tests skip when `os.fchmod` is missing; CPython 3.13 adds `os.fchmod` on Windows, so they ran, and `MappingStore` refused the temporary file because Windows does not keep POSIX mode `0660`. That is a test portability defect tracked in #1771; the application does not run `MappingStore` on Windows. This run covers the Python portable selection only, not the full Windows `dev_check.py --full` wrapper; the POSIX-only performance baseline and source gates ran on Linux. The Windows result does not claim POSIX coverage.

## Published image scan

Pending publication.

## Post-publish deployment targets

Pending publication.
