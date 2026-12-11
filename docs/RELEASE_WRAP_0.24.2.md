# Release wrap: v0.24.2

Published: pending

Release mode: full
Previous release tag: `v0.24.1`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

Source freeze: [#1768](https://github.com/gcs8/truenas-jbod-ui/pull/1768) at `f4b51835d8ff931aedd2c47540235fb1ade2d04d`. Public demo, screenshots and this wrap: [#1769](https://github.com/gcs8/truenas-jbod-ui/pull/1769), which changes only `public-demo/`, screenshot images, the screenshot manifest and review, the release links in `wiki/Home.md`, and this file. No Docker build input changed after the freeze, so every image gate below stands on the image built from `f4b51835`.

Changelog coverage: pass (31 PRs)

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | Stable patch from `main`. #1768 bumped `app/__init__.py`, `package.json` and `package-lock.json` to 0.24.2 and collected all 31 fragments with `scripts/changelog_fragments.py collect`; earlier release sections are byte-identical. `check_release_changelog_coverage.py v0.24.1 "## v0.24.2 - 2026-12-11"` passed for 31 PRs. Refs #1767, #1768. | Pass | |
| Python unit and syntax gates | yes | [CI Preflight on `f4b51835`](https://github.com/gcs8/truenas-jbod-ui/actions/runs/48740004733): [Python 3.12](https://github.com/gcs8/truenas-jbod-ui/actions/runs/48740004733/job/149832453673) and [Python 3.14](https://github.com/gcs8/truenas-jbod-ui/actions/runs/48740004733/job/149832453605) compile and unittest jobs and all eight unittest shards passed; CodeQL passed. Local release-targeted suites passed 2,477 tests. Local full gate: Pass with one environment-only meter deviation, detailed below. Windows portable suite: Pass, detailed below. | Pass | |
| JavaScript syntax gates | yes | CI Preflight passed JavaScript syntax and npm lock checks on `f4b51835`. The local full gate ran 2,699 JavaScript unit tests: 2,691 passed, 8 skipped, 0 failed. | Pass | |
| Docker build and health gates | yes | Production container smoke, image-only upgrade smoke and hardened/interrupted/segmented upgrade smoke passed in CI Preflight on `f4b51835`. A separate local build from `f4b51835` produced `sha256:c282d95ccdfba769ebcae567e5fc48ec44d33cedb5038c18678817fd26c6f669` with OCI revision `f4b51835`; a network-disabled container reported version 0.24.2, ran as 10001:10001, returned 200 from `/livez` and `/healthz`, and was removed. Installed Debian packages met every floor: `openssl`, `libssl3t64` and `openssl-provider-legacy` `3.5.10-1~deb13u1`, `libzstd1` `1.5.7+dfsg-1+deb13u1`, `libc6` and `libc-bin` `2.41-12+deb13u6`. Refs #1723, #1764. | Pass | |
| Optional-sidecar runtime matrix | yes | The [hosted release fixture run](https://github.com/gcs8/truenas-jbod-ui/actions/runs/48737378746) passed on the #1768 head, whose tree is identical to `f4b51835`. The local digest-pinned matrix on the candidate image also passed all eight (`compose_runtime_matrix=ok variants=8 ui_alias_cycles=5 ui_mapping_cycles=5 admin_setup_cycles=1 scheduler_disabled_cycles=1 scheduler_backup_cycles=1 ui_journal_read_cycles=2`) with its release fixture checks (offline browser, app perf, History perf). Its runtime and Compose resources were verified absent. | Pass | |
| Full Playwright/browser gates | yes | All four fixture browser legs and the admin clean-room browser job passed in CI Preflight on `f4b51835`. On the candidate image, the restored offline browser checks passed on the default `tar.zst`, explicit `7z` and live-read-only restores: 17 passed and one skipped each. The live-read-only smoke passed 16 tests and skipped the same two conditional checks as v0.24.1 (History refresh action without a History URL; auto-refresh timing with UI perf timing disabled). | Pass | |
| Feature-specific live API/UI gates | yes | On the restored live-read-only stack, a read-only API readback of all eight configured systems (CORE, SCALE, Linux, QuantaStor, ESXi) returned 200 for every inventory, enclosure, storage-view and Storage Fabric read; History status and overview, History health, Admin runtime, Admin state and Admin health answered 200 (`FEATURE_SUMMARY systems=8 failures=0`). For #1736, a gzip inventory read returned `Content-Encoding: gzip` with a weak ETag, and a repeat with `If-None-Match` returned 304 with the same ETag. The authenticated SSH action and admin response projection (#1767) is covered by synthetic handler tests; no live write or LED action ran. No live deployment was changed. | Pass | |
| Local release perf harnesses | yes | On a disposable synthetic-fixture stack running the candidate image, the application harness ran nine workflows and the History harness ran four, three iterations each, with exit 0. The UI inventory read returned 200 and the History collector finished a clean cycle before timing; collector background failures stayed at 0. CSV, JSON and Markdown trails were retained privately. | Pass | |
| Linux QA restore gate | yes | Candidate image `sha256:c282d95c…f669` from `f4b51835`. Default encrypted archive: observed packaging `tar.zst`, export source `0.24.0-rc.5`, schema 2, 18 members, eight systems; import, two-container restart survival and aggregate count match passed; offline browser 17 passed, 1 skipped. Explicit encrypted archive: observed packaging `7z`, export source `0.24.0-rc.5`, schema 2, 18 members, eight systems; same results. A live-read-only restore of a `0.22.2` `7z` backup also passed import, restart survival, count reconciliation, live History collection and the live smoke. Host keys were seeded from existing pins and none was learned. Each receipt is retained privately; cleanup was verified. | Pass | |
| Restored Linux QA perf harnesses | yes | On the restored live-read-only stack, the application harness and then the History harness each ran three iterations, serially, with the `release-candidate-linux-qa-restore` and `release-candidate-history-linux-qa-restore` labels. CSV, JSON and Markdown trails were retained privately. | Pass | |
| Snapshot/export/offline artifact gate | yes | Against the restored live-read-only UI, a redacted snapshot estimate matched the downloaded bytes and both size headers for Auto and for forced ZIP packaging. Both exported HTML files opened offline in Chromium with no external request and no page error. | Pass | |
| Docs/wiki/public-demo gate | yes | #1768 changed `CHANGELOG.md`, `docs/RELEASE_NOTES_0.24.2.md`, `docs/ROADMAP.md` and `wiki/Upgrading.md`; #1766 changed `wiki/Troubleshooting.md`; #1769 points `wiki/Home.md` at the v0.24.2 notes and wrap. `check_public_docs.py`, `test_public_doc_privacy` and `test_public_docs_contract` passed. `public-demo/index.html` was rebuilt from `f4b51835` and `build_public_demo.py --check`, `check_public_demo_artifact.py --require-current`, `check_public_screenshots.py` and `validate_release_wrap.py 0.24.2 --public-demo-only` passed. The [pinned recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/48740057137) reproduced both PNGs byte for byte across two captures, and both images [passed review](PUBLIC_SCREENSHOT_REVIEW.md). The 60-bay Connections mini map clipping in the overview (#1770) is identical in v0.24.1 and is not a regression. | Pass | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki, public demo | Blocked | |
| GHCR publish verification | yes | Pending GitHub release and `Publish GHCR Image` run. | Blocked | |
| Deployment refresh/sniff tests | yes | Pending GHCR publication. | Blocked | |
| Post-release reopen | yes | Pending deployment evidence. | Blocked | |

### Local full-suite deviation

Linux `dev_check --full` at `f4b51835` ran 7,701 Python tests and exited `1` with nine skips and one failure. As in v0.24.1, the only failure was the StorCLI virtual-drive meter: 216 traced Python lines instead of 214 under CPython 3.12.3. Both tests in that class passed inside the network-disabled candidate image under CPython 3.12.16. This is an accepted test portability deviation, not a native full-suite success. Refs #1679.

### Windows scope

On a clean checkout at `f4b51835`, the 66-module Windows portable selection under CPython 3.12.14 ran 1,510 tests with 30 skips and no failures; exit `0`. An earlier run under CPython 3.13.9 reported four errors in `tests.test_ipmi_duplicate_bays`: CPython 3.13 adds `os.fchmod` on Windows, so the test's skip guard no longer skips the POSIX mode check. That is a test portability defect tracked in #1771; the application does not run `MappingStore` on Windows. The Windows result does not claim POSIX coverage.

## Published image scan

Pending publication.

## Post-publish deployment targets

Pending publication.
