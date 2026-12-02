# Release wrap: v0.24.0

Date: `2026-12-01`

Release mode: full
Previous release tag: `v0.24.0-rc.5`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

Release branch: `release/v0.24.0`. Base: `58e2e1aeba5322180d6fa2b53244c8dec4b0423b`. Release source: `3ffa86af68178aaa1b55e99034bb04b255b19fd9`. The public demo and screenshot commits follow the release source without changing shipped files.

Changelog coverage: pass (2 PRs)

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | Compared 233 shipped paths, including all 178 Docker COPY inputs, against rc.5. The only shipped change is the version literal; package metadata is also version-only. The two non-shipped demo tooling fixes are included. Refs #1619, #1620. | Pass | |
| Python unit and syntax gates | yes | Linux `dev_check --full` on `ca329e26` ran 7,346 unit tests, with seven skips and no failures. The Windows test-only follow-up passed all 96 focused POSIX tests and both Python CI versions on `29069ef8`. | Pass | |
| JavaScript syntax gates | yes | Linux `dev_check --full` on `ca329e26` passed syntax and ran 2,627 JavaScript tests: 2,622 passed, five skipped, none failed. The [hosted JavaScript gate](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46803593968/job/143196067063) passed after the Windows-only test correction. | Pass | |
| Docker build and health gates | yes | amd64 build and unprivileged, network-disabled version/readability smoke passed on `c9b106609d87f6882731937cd7144940d9783ee0`. Trivy 0.76.2 reported zero secret findings and one known High package finding (`libzstd1`, CVE-2026-124851). Production was not touched. Refs #1556. | Pass | |
| Optional-sidecar runtime matrix | yes | Carried from rc.5: all eight Compose variants passed. | Pass | |
| Full Playwright/browser gates | yes | All four fixture legs and the Admin clean-room job passed on `29069ef8` in [Preflight](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46803593968). Includes the checked demo and generated current-source fixture. Live browser evidence carries from rc.5; it was not replayed. | Pass | |
| Feature-specific live API/UI gates | yes | Carried from rc.5: disposable CORE 11/11, read-only live checks, 157 matched API observations and 42/42 native crawl groups with separately recorded controller failure. No stable candidate deployment. | Pass | |
| Local release perf harnesses | yes | Carried from rc.5: matched application and History comparisons, three runs each. | Pass | |
| Linux QA restore gate | yes | Carried from rc.5: encrypted FULL default `tar.zst` and explicit `7z` round trips, legacy `7z` restore, segmented FULL History round trip and count/restart verification. | Pass | |
| Restored Linux QA perf harnesses | yes | Carried from rc.5: stock application and History runs, three iterations each, and mapping readback. | Pass | |
| Snapshot/export/offline artifact gate | yes | Carried from rc.5: source and restored HTML/ZIP exports and offline rendering; cold estimate matched download bytes and size headers. | Pass | |
| Windows portable suite | yes | `dev_check --full --verbose` selected 66 portable modules on Windows Server 2022 using Python 3.12.10 and Node 24.21.0. Its unittest phase on `29069ef8` ran 1,473 tests, with 28 skips and no failures or errors. The portable Python result does not qualify the later JavaScript phase or any POSIX-only checks. | Pass | |
| Docs/wiki/public-demo gate | yes | Reviewed Home and Upgrading source and both synthetic images; wiki link and privacy checks passed. Schema-4 demo currentness and `--public-demo-only` passed. [Exact PNG review](PUBLIC_SCREENSHOT_REVIEW.md); [pinned tool qualification](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46800217458) and [candidate capture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46800450961) each matched both runs byte-for-byte. | Pass | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki, public demo | Blocked | |
| GHCR publish verification | yes | Release tag and image publication pending. | Blocked | |
| Deployment refresh/sniff tests | yes | Stable image refresh, backup, rollback and independent readback pending. | Blocked | |
| Post-release reopen | yes | Deployment evidence and final validation pending. | Blocked | |

## Carried runtime qualification

The [v0.24.0-rc.5 wrap](RELEASE_WRAP_0.24.0-rc.5.md) records the live qualification on `b53be9ec7242bb6d2af230bebdaef4fa894c126d` and published image digest `sha256:477ceec407512f788951f6e1cbbaf824db4578aaf2f63ee334ed95b6c54dea6d`. Its deployment and Archive comparator receipts apply to rc.5, not to a deployed stable image. Carry is based on the shipped-file comparison, not an assertion that any stable deployment ran.

The maintainer accepted the single rc.5 inventory 503 as a designed refresh-wait response based on timing and the refresh evidence. The original response header and body were not retained. No live test was rerun for that event in this release preparation.

## Windows skip record

- **fcntl-dependent history/backup import graph:** 109 suites require POSIX locking for History, backup, application or route imports.
- **POSIX filesystem and identity semantics:** 40 suites require POSIX ownership, modes, links, descriptors or process identity.
- **Windows event-loop timing:** Five suites assert deadlines under 200 ms that are not reliable on the Windows event loop.
- **Bash syntax tooling:** One suite invokes `bash -n`, which may not be available when only a WSL launcher is installed.
- **Topology mutation runner self-tests:** One suite targets the Linux CI mutation runners.
- **Linux singleton runner trial:** One suite requires Bash and hardened Linux runner pods.
- **Performance baseline:** Its history-store fixture requires POSIX directory-descriptor inspection.
- **Prometheus alert rules:** Optional `promtool` was not installed on this runner.

The portable unittest selection itself reported 28 skips, including seven precise POSIX cases: two IPMI correlation tests that persist mappings using descriptor modes and five saved TLS status route tests that start Admin and require POSIX `flock`. Those seven ran on Linux. The beta-wrap fixtures were corrected to preserve exact newline bytes; the validator and shipped code did not change.
