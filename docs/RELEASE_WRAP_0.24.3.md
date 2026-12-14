# Release wrap: v0.24.3

Prepared: December 14, 2026

Release mode: full
Previous release tag: `v0.24.2`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

Source freeze: [#1811](https://github.com/gcs8/truenas-jbod-ui/pull/1811) at `c8db92a01a556a18fce4a5b4758d7341cbf61722`. It bumps the version to 0.24.3, collects the five changelog fragments and adds the release notes; no runtime code changed in it beyond the version assignments. Public demo, screenshots and this wrap: [#1812](https://github.com/gcs8/truenas-jbod-ui/pull/1812), which changes only `public-demo/`, the checked-in screenshots, their manifest and review, the release links in `wiki/Home.md`, and this file. No Docker build input changes after `c8db92a0`, so every image gate below stands on the image built from it.

Changelog coverage: pass (6 PRs)

The v0.24.3 section names six pull requests (#1778, #1780, #1781, #1793, #1808 and #1811). The other pull requests merged since v0.24.2 carry `no-changelog` (#1776, #1779, #1782, #1787, #1788) or `dependencies` (#1761, #1762, #1763).

## Scope

This stable patch carries the TrueNAS SCALE service-account setup fix (#1793), Admin validation errors that no longer return submitted values (#1808), serialized CORE controller reads across SSH sessions in one service (#1778), History backup staging under setgid parents (#1780), and 60-bay Connections map labels (#1781), plus routine dependency updates.

Before the freeze, `main` at `1efae017` (#1793) passed a real Admin service-account bootstrap against a disposable TrueNAS SCALE test VM: refusal of the built-in administrator, read-only rules installed and verified through the middleware, optional write rules added and removed again, and an unusable root login refused, with the VM's user, group and sudoers state restored and verified afterwards. A disposable TrueNAS CORE 13 VM passed the same account create, read and write cycle as a regression check. Between `1efae017` and the freeze only #1808 (the Admin validation error handler) and the release metadata changed.

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | Stable patch from `main`. #1811 bumped `app/__init__.py`, `package.json` and `package-lock.json` to 0.24.3 (version assignments only) and collected five fragments with `scripts/changelog_fragments.py collect`; Highlights, Upgrade notes and the #1811 Docs line were written by hand. Earlier release sections are byte-identical. `check_release_changelog_coverage.py v0.24.2 "## v0.24.3 - 2026-12-14"` with the merged pull request list passed for 6 PRs. Only `changelog.d/README.md` remains. Refs #1811. | Pass | |
| Python unit and syntax gates | yes | [CI Preflight on `c8db92a0`](https://github.com/gcs8/truenas-jbod-ui/actions/runs/49236464723) passed, including Python 3.12 and 3.14 compile and unittest jobs and all eight unittest shards. [CodeQL on `c8db92a0`](https://github.com/gcs8/truenas-jbod-ui/actions/runs/49236464745) passed. Local full gate: Pass with one environment-only meter deviation, detailed below. Windows portable suite: Pass, detailed below. | Pass | |
| JavaScript syntax gates | yes | CI Preflight passed JavaScript syntax and npm lock checks on `c8db92a0`. The local full gate ran 2,699 JavaScript unit tests: 2,691 passed, 8 skipped, 0 failed. | Pass | |
| Docker build and health gates | yes | Production container smoke, image-only upgrade smoke and hardened/interrupted/segmented upgrade smoke passed in CI Preflight on `c8db92a0`. A separate local build from `c8db92a0` produced `sha256:3acb74d4a46b37f681f9d22396c9f3df042c9a1b1b040dff37adc4db11747c22` with OCI revision `c8db92a0`. In network-disabled containers, removed afterwards, the image reported version 0.24.3 and ran as 10001:10001, and returned 200 from `/livez` and `/healthz`; a Compose build of the same source passed the same health smoke. Installed Debian packages met every floor: `openssl`, `libssl3t64` and `openssl-provider-legacy` `3.5.10-1~deb13u1`, `libzstd1` `1.5.7+dfsg-1+deb13u1`, `libc6` and `libc-bin` `2.41-12+deb13u6`. | Pass | |
| Optional-sidecar runtime matrix | yes | @@MATRIX@@ | @@MATRIX_RESULT@@ | |
| Full Playwright/browser gates | yes | All four fixture browser legs and the admin clean-room browser job passed in CI Preflight on `c8db92a0`. @@BROWSER@@ | @@BROWSER_RESULT@@ | |
| Feature-specific live API/UI gates | yes | @@FEATURE@@ | @@FEATURE_RESULT@@ | |
| Local release perf harnesses | yes | @@LOCALPERF@@ | @@LOCALPERF_RESULT@@ | |
| Linux QA restore gate | yes | @@RESTORE@@ | @@RESTORE_RESULT@@ | |
| Restored Linux QA perf harnesses | yes | @@RPERF@@ | @@RPERF_RESULT@@ | |
| Snapshot/export/offline artifact gate | yes | @@SNAP@@ | @@SNAP_RESULT@@ | |
| Docs/wiki/public-demo gate | yes | #1811 changed `CHANGELOG.md`, `docs/RELEASE_NOTES_0.24.3.md`, `docs/ROADMAP.md` and `wiki/Upgrading.md`; #1793 changed `docs/SSH_READ_ONLY_SETUP.md`, `wiki/SSH-Setup-and-Sudo.md` and `wiki/TrueNAS-SCALE-Setup.md` for the SCALE middleware setup; #1779 archived the v0.24.1 notes and wrap and updated their links in `wiki/Home.md` and `wiki/Upgrading.md`; #1812 points `wiki/Home.md` at the v0.24.3 notes and wrap. `check_public_docs.py`, `test_public_doc_privacy` and `test_public_docs_contract` passed. `public-demo/index.html` was rebuilt from `c8db92a0` (artifact SHA-256 `f6a00f3764da361a7fd3c8dd7d81362575b0df6caee4a077f1f129d1e39d8951`); its diff is the version text and the #1781 Connections CSS. On the #1812 head `53477fc8`, `tests.test_public_demo_fixture` and `tests.test_public_demo_deterministic` passed 63 tests; `build_public_demo.py --check`, `check_public_demo_artifact.py --require-current`, `check_public_screenshots.py` and `validate_release_wrap.py 0.24.3 --public-demo-only` passed; `qa/public-demo.spec.js` passed 12 of 12 against the rebuilt artifact. The [pinned recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/49237796027) of `c816d020` (the #1812 commit that adds the rebuilt demo, whose `public-demo/index.html` is byte-identical at the head) reproduced both PNGs byte for byte across two captures, and the images [passed review](PUBLIC_SCREENSHOT_REVIEW.md); the 60-bay Connections maps no longer clip (#1781). | Pass | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki, public demo | Blocked | |
| GHCR publish verification | yes | Pending publication of the GitHub release. | Blocked | |
| Deployment refresh/sniff tests | yes | Pending publication. | Blocked | |
| Post-release reopen | yes | Pending publication and deployment. | Blocked | |

### Local full-suite deviation

Linux `dev_check --full` on the #1811 head `b57b6625`, whose tree `13c70f2628074d449efcd082107d0646cdcca20b` is identical to `c8db92a0^{tree}`, under CPython 3.12.3 ran 7,710 Python tests and exited `1` with nine skips and one failure. As in v0.24.1 and v0.24.2, the only failure was the StorCLI virtual-drive meter: 216 traced Python lines instead of 214. Both tests in that class passed inside the network-disabled candidate image under CPython 3.12.16. Every other wrapper check passed except the optional Prometheus rule gate, skipped because `promtool` is not installed locally; CI runs it. This is an accepted test portability deviation, not a native full-suite success. Refs #1679.

### Windows scope

On a clean checkout of the #1811 head `b57b6625` (tree `13c70f26`, identical to `c8db92a0`), the 66-module Windows portable selection (`WINDOWS_PORTABLE_TEST_MODULES` in `scripts/dev_check.py`) under CPython 3.12.14 ran 1,510 tests with 30 skips and no failures; exit `0`. The totals equal v0.24.2's; the tests added since then are in modules outside the portable selection. The excluded categories and named skips are the same as in v0.24.2: the `fcntl`-dependent history/backup import graph, POSIX filesystem and identity semantics, Windows event-loop timing, Bash syntax tooling, Topology mutation runner self-tests, and the Linux singleton runner trial; skips in `test_history_released_schema_upgrades` (7), `test_tls_trust` (5), `test_public_docs_contract` (5), `test_system_setup_api_dialect` (3), `test_startup_config` (2), `test_ipmi_duplicate_bays` (2), and one each in `test_changelog_fragments`, `test_logging_config`, `test_prometheus_alert_rules`, `test_ci_browser_legs`, `test_unittest_identities` and `test_unittest_shards`. This run covers the Python portable selection only and does not claim POSIX coverage.
