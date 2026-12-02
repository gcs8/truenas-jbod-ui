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
| Twin crawl | yes | Phase B per `D-TNJ-20261201-RC5-CRAWLGATE`: 42/42 read-only groups accepted on the published image, Admin last. See [deployed examination](#deployed-examination). | Pass | |
| Topology viewport and first row | yes | Human review of deployed captures at 1600 and 3840 px in Fit and Actual size: the trace and pin band remains visible and does not cover the first row. | Pass | |
| Docs/wiki/public-demo gate | yes | Release docs, public-safe fixtures, and checked-in demo policy checks passed. Demo rebuilding waits for stable; external wiki publication is separate. | Pass | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki | Blocked | |
| GHCR publish verification | yes | [Registry receipt](#registry-receipt): immutable published artifact and source revision; versioned, SHA, and dev aliases verified; stable unchanged. | Pass | |
| Deployment refresh/sniff tests | yes | [Deployment receipts](#deployment-receipts): exact helper deployments with verified backup and runtime readback; health, retention, read-only API/browser and resource checks; production unchanged. | Pass | |
| Post-release reopen | yes | Final validation and Phase B acceptance must precede reopen. | Blocked | |

## Phase A crawl disposition

The three completed groups exited zero with safety `ok`, 212 native captures, and no unknown errors, blocked requests or admitted writes. The later Phase A provisioning attempt completed the seed import, but its candidate-versus-twin inventory comparison failed. It ran no additional crawl group. Independent readback verified the original QA twin after recovery. The incomplete Phase A run does not qualify the release crawl or deployed inventory parity.

The only new accepted finding is [#1114](https://github.com/gcs8/truenas-jbod-ui/issues/1114) `control-overlap` at exactly 390 px, where both controls match `div#slot-grid > div.nvme-carrier-canvas > button.slot-tile.storage-view-slot`. A matched offline fixture reproduced all three overlaps on rc.4 and rc.5. No different type, control pair, or width is admitted. The deployed-twin gate must stop on an unexplained finding, safety failure, or a different #1114 shape.

## Published prerelease

The annotated [v0.24.0-rc.5 tag](https://github.com/gcs8/truenas-jbod-ui/releases/tag/v0.24.0-rc.5) resolves to `b53be9ec7242bb6d2af230bebdaef4fa894c126d`.
Exact-merge [CI Preflight](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46738578513) and [CodeQL](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46738578631) passed. This is not v0.24.0 final.

### Registry receipt

[Publish GHCR Image](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46745333276) passed for `b53be9ec7242bb6d2af230bebdaef4fa894c126d`. Both the registry manifest and image revision label were read back. The immutable image is `ghcr.io/gcs8/truenas-jbod-ui@sha256:477ceec407512f788951f6e1cbbaf824db4578aaf2f63ee334ed95b6c54dea6d`.

| Alias | Observed index digest |
| --- | --- |
| `dev` | `sha256:477ceec407512f788951f6e1cbbaf824db4578aaf2f63ee334ed95b6c54dea6d` |
| `0.24.0-rc.5` | `sha256:477ceec407512f788951f6e1cbbaf824db4578aaf2f63ee334ed95b6c54dea6d` |
| `v0.24.0-rc.5` | `sha256:477ceec407512f788951f6e1cbbaf824db4578aaf2f63ee334ed95b6c54dea6d` |
| `sha-b53be9e` | `sha256:477ceec407512f788951f6e1cbbaf824db4578aaf2f63ee334ed95b6c54dea6d` |
| `sha-b53be9ec7242bb6d2af230bebdaef4fa894c126d` | `sha256:477ceec407512f788951f6e1cbbaf824db4578aaf2f63ee334ed95b6c54dea6d` |
| `latest` and `v0.23.1` | `sha256:ad76e6f5076689e5c49b66d535716f6415c6313aeaec59536d76366e70a4b813` (unchanged) |

`dev` previously resolved to `sha256:b9b0486441e93c389d2fbd4d8b8f2a1078eb97a41dd92c5de87c68c52a36d75f`. Trivy 0.76.2 scanned the exact prerelease and stable targets. Existing high-severity `libzstd1` advisory only, Refs [#1556](https://github.com/gcs8/truenas-jbod-ui/issues/1556). No High/Critical secret matches.

## Deployment receipts

- QA twin: checksummed backup, helper update and independent verify exited zero, exact rc.4 rollback image `sha256:b9b0486441e93c389d2fbd4d8b8f2a1078eb97a41dd92c5de87c68c52a36d75f` retained. Compose inputs and protected files remained unchanged; retention and independent fences, health and zero restart/OOM checks passed. Both running service image IDs were `sha256:477ceec407512f788951f6e1cbbaf824db4578aaf2f63ee334ed95b6c54dea6d`. Final independent counters read at 2026-12-01 7:34:17 PM ET.
- Secondary test installation: identity confirmed, checksummed backup and SQLite quick check, helper update and independent verify passed with unchanged operator override and retained rc.4 rollback image. Three healthy fenced services used `sha256:477ceec407512f788951f6e1cbbaf824db4578aaf2f63ee334ed95b6c54dea6d`, with unchanged disk retention, 30 read-only HTTP 200 API checks and zero restarts/OOM. First independent inventory source read was healthy; no retry was needed. Both guarded browser widths passed.

## Deployed examination

- Compared 157 observed API requests against the original reference, with 0 reasoned cold-discovery status changes and 0 dependent reads not executed. No unrelated row differences. Delayed Archive checks were taken while source activity was idle. Alerts and failed-alert mail were unchanged; no persistent new QA-origin sessions were found under the session gate. Sampled resource and independent runtime checks passed.
- The Phase B deployed-twin crawl required by `D-TNJ-20261201-RC5-CRAWLGATE` accepted 42/42 groups with Admin last. It recorded 1,021 states and 1,832 captures, with zero admitted writes, LED actions, guard blocks or unclassified findings after exact finding classification. Known groups: 150 under [#1103](https://github.com/gcs8/truenas-jbod-ui/issues/1103), 119 under [#1110](https://github.com/gcs8/truenas-jbod-ui/issues/1110), 0 under [#1114](https://github.com/gcs8/truenas-jbod-ui/issues/1114), 0 under [#1594](https://github.com/gcs8/truenas-jbod-ui/issues/1594), 0 under [#1597](https://github.com/gcs8/truenas-jbod-ui/issues/1597). The native pre-classification unknown-error count was 2; both rows matched the exact slot-tile accessibility rule. Admin's cold orphan count returned HTTP 202 without the old settle timeout; completion of the count was not observed in this window.
- The post-crawl log wrapper exited 1 on a local missing import; the 42 native groups, report merge, independent runtime readback, and Archive/resource checks passed. A separate log review retained one inventory HTTP 503. Its response reason was not captured, so it is not attributed to the cold-discovery fix or to a regression. The maintainer accepted the native crawl and offline reconciliation without a repeat live run.
- Actual size and Fit captures at 1600 and 3840 px passed native-resolution human review: the trace and pin band stayed visible and did not obscure the first row. No recurrence of [#1595](https://github.com/gcs8/truenas-jbod-ui/issues/1595)'s prior visual shape.
- 6 issue notices read back; [#1595](https://github.com/gcs8/truenas-jbod-ui/issues/1595) closed after deployed verification. Final validation and reopen remain blocked by owner-held external wiki publication. No production, stable, wiki or demo changes.
