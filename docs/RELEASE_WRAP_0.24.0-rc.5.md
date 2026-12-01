# Release wrap: v0.24.0-rc.5

Date: `2026-12-01`

Release mode: full
Previous release tag: `v0.24.0-rc.4`

## Scope

Release branch: `release/v0.24.0-rc.5`.
Base: `main` at `47cb7df1d586c0388556c6283c63c4b9b78edc4f`.
Qualification cut: `628700b4f635c451a65076f8ecb33e4b0cbc8bf3`.
QA image: `sha256:3c48941cee63376f29ecda9ecaa5b0164a62ed24c043c969b86364c79d79a75c`.
See `docs/RELEASE_CHECKLIST.md` for prerelease requirements. No rc.4 verdicts carry forward.

Changelog coverage: pass (6 PRs)

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | Changelog accounts for all six PRs. The resolver emits the version aliases and `dev`, not `latest`. Exact-cut CI Preflight passed 29/29; CodeQL 2/2, dependency audit, secret scan and trusted test removal passed. This is evidence for the runtime-tested cut, not the docs-only PR head. | Pass | |
| Python unit and syntax gates | yes | Exact-cut `dev_check --full` ran 7,345 Python tests, with 7 skipped and none failed. Compilation and CI aggregates passed. | Pass | |
| JavaScript syntax gates | yes | Syntax checks passed. 2,620 tests passed, 5 skipped, none failed or cancelled. | Pass | |
| Docker build and health gates | yes | Standard and umask-077 builds passed. All 178 shipped files were readable by the runtime UID. Scan verified patched zlib and found no secrets. The sole HIGH package finding is tracked in [#1556](https://github.com/gcs8/truenas-jbod-ui/issues/1556). Independent readback confirmed the original QA twin IDs and images, healthy services, zero restarts or OOM kills, and no disposable resources left. | Pass | |
| Optional-sidecar runtime matrix | yes | All 8 Compose variants passed, including scheduler, journal reads, alias/mapping and Admin setup checks. | Pass | |
| Full Playwright/browser gates | yes | All 16 fixture, Admin and generated-demo specs passed (614 tests, no skips or failures). The deployed-twin crawl and its native visual review are separately required in Phase B; this is not a full-crawl pass. | Pass | |
| Feature-specific live API/UI gates | yes | Disposable CORE passed 11/11 with verified cleanup. Read-only membership, live storage/feature and collection checks passed. The History census verified no segment-file byte or metadata changes across the census. End-of-crawl segment parity was not reached. The read-only appliance observation closed with no alert, failed-alert-mail or attributable session increase. | Pass | |
| Local release perf harnesses | yes | Application and History each completed three iterations on matched rc.4 and rc.5 live-source copies using the same seed, config, and harness. CSV/JSON retained. The egress-blocked copy has no reachable inventory, so earlier offline numbers are not comparable. | Pass | |
| Linux QA restore gate | yes | Beta seed restore, fresh encrypted FULL default `tar.zst` and explicit `7z` export/restore round trips, legacy live `7z` restore, and restored-copy segmented FULL History round trip passed on the exact cut, with count reconciliation and restart checks. | Pass | |
| Restored Linux QA perf harnesses | yes | Stock application and History runs passed with three iterations each, CSV/JSON, and separate full-workflow mapping readback. | Pass | |
| Snapshot/export/offline artifact gate | yes | Source and restored HTML/ZIP export and offline render passed. Cold estimate matched the download's exact byte count and both size headers. | Pass | |
| Snapshot estimate response contract | yes | Warm and stale HTTP estimates retained all 36 rc.4 fields and JSON types. | Pass | |
| Cold inventory and History continuity | yes | First inventory reads passed for all configured systems after restart. Five reads of an intentionally unreachable source returned reasoned 503 responses with one source attempt within the cache window. Healthy History advanced and the original configuration was restored. | Pass | |
| Cold SMART batch | yes | The first cold batch completed in under a second with no qualified 60-second abort or retry. | Pass | |
| Admin orphaned History | yes | Fresh Admin returned counting (202) in under one second. The completed list and exact purge preview agreed. No purge was submitted. | Pass | |
| Twin crawl | yes | Deferred to Phase B by owner decision `D-TNJ-20261201-RC5-CRAWLGATE` (Phase A: chunks 1–3 PASS, narrow [#1114](https://github.com/gcs8/truenas-jbod-ui/issues/1114) acceptance). Run all 42 groups on the deployed twin under Deployment refresh/sniff tests. | Blocked | |
| Topology viewport and first row | yes | The dedicated native Fit/Actual size review at 1600 and 3840 px on both data families did not run in Phase A. Record it with the Phase B deployed-twin crawl; no visual pass claimed here. | Blocked | |
| Docs/wiki/public-demo gate | yes | Release docs, public-safe fixtures, and checked-in demo policy checks passed. Demo rebuilding waits for stable; external wiki publication is separate. | Pass | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki | Blocked | |
| GHCR publish verification | yes | Not yet published. Only `dev` and versioned prerelease aliases are authorized for Phase B. | Blocked | |
| Deployment refresh/sniff tests | yes | Not yet deployed. Owner decision `D-TNJ-20261201-RC5-CRAWLGATE` makes the full 42-group deployed-twin crawl the required Phase B crawl gate. Include the dedicated native Topology review and final readback in deployed acceptance. Roll back the twin and secondary validation installation if the crawl fails. | Blocked | |
| Post-release reopen | yes | Final validation and Phase B acceptance must precede reopen. | Blocked | |

## Phase A crawl disposition

The three completed groups exited zero with safety `ok`, 212 native captures, and no unknown errors, blocked requests or admitted writes. The later Phase A provisioning attempt completed the seed import, but its candidate-versus-twin inventory comparison failed. It ran no additional crawl group. Independent readback verified the original QA twin after recovery. The incomplete Phase A run does not qualify the release crawl or deployed inventory parity.

The only new accepted finding is [#1114](https://github.com/gcs8/truenas-jbod-ui/issues/1114) `control-overlap` at exactly 390 px, where both controls match `div#slot-grid > div.nvme-carrier-canvas > button.slot-tile.storage-view-slot`. A matched offline fixture reproduced all three overlaps on rc.4 and rc.5. No different type, control pair, or width is admitted. The deployed-twin gate must stop on an unexplained finding, safety failure, or a different #1114 shape.
