# Release wrap: v0.24.0-rc.4

Date: `2026-11-29`

Release mode: full
Previous release tag: `v0.24.0-rc.3`

## Scope

Release branch: `release/v0.24.0-rc.4`.
Base: `main` at `461fbb06522a1f02fa05aed87dc8fbaa258faf74`, including #1588 and #1592.
The tag, registry publication and deployment are outside phase A. All
qualification runs are fresh on the re-cut. No runtime results carry forward
from an earlier cut. See `docs/RELEASE_CHECKLIST.md` for the prerelease requirements.

Qualification cut: `72a2676f166c61515ae04e047353863a745f9092`.
Local QA image: `sha256:4cbf35e35f47a63fd03168c2db8f4db40c2b97d39c78bb00651d9d850da493f7`.

Phase A passed on the cut. The published merge has the same shipped inputs.
Phase B publication and readback are recorded below; this docs-only update does not change the tag or image.

Changelog coverage: pass (21 PRs)

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | Additive re-cut includes #1588 and #1592. Changelog covers 21 required PRs and the resolver emits only the two version aliases plus dev. Exact-cut CI Preflight run 46390189412 passed 29/29 on attempt 1. CodeQL 2/2, dependency audit, full-history secret scan and trusted test removal passed. | Pass | |
| Python unit and syntax gates | yes | Clean exact-cut dev_check --full: 7,330 tests run, 7 skipped, zero failures. Compile and source checks passed; both exact-cut CI Python aggregates passed. | Pass | |
| JavaScript syntax gates | yes | Exact-cut syntax passed; 2,613 unit tests passed, 5 skipped, no failures. | Pass | |
| Docker build and health gates | yes | The exact-cut image was built from a checkout with standard modes. Native checks confirmed readable application files and entrypoint access under both service identities. The exact image passed OCI identity and package scan checks; the sole HIGH package finding is tracked in [#1556](https://github.com/gcs8/truenas-jbod-ui/issues/1556). The original QA twin was restored and independently verified healthy with zero restarts and no QA resources remaining. | Pass | |
| Optional-sidecar runtime matrix | yes | Fresh exact-cut 8/8 Compose variants passed, including scheduler, journal read, alias, mapping and Admin setup checks. | Pass | |
| Full Playwright/browser gates | yes | All 16 fixture, Admin and demo browser specs passed (607 tests). Read-only crawl passed 42/42 chunks, with 1,021 states, 1,732 captures, zero unknown errors, guard blocks or writes. Native visual review covered real 60- and 24-bay Topology at 1600, 3840 px. The earlier denied navigation did not recur after removing the private visual observer. Known exceptions: [#1594](https://github.com/gcs8/truenas-jbod-ui/issues/1594) for verified 15-second SMART timeouts and [#1595](https://github.com/gcs8/truenas-jbod-ui/issues/1595) for minor fitted/pinned label clipping. | Pass | |
| Feature-specific live API/UI gates | yes | Fresh CORE 11/11 with cleanup and read-only membership comparison 53/53. Live feature checks and read-only census passed, with end-of-hold segment byte and metadata parity. Grouped appliance session and mail readbacks showed no qualifying attributable increase. | Pass | |
| Local release perf harnesses | yes | Fresh app and History runs passed on the egress-blocked restored copy, three iterations each. The snapshot estimate no longer blocks that run. Native CSV and JSON retained. | Pass | |
| Linux QA restore gate | yes | Fresh FULL encrypted tar.zst and explicit 7z export and offline round trips passed. Legacy live restore, count/restart/browser readback and the restored-copy FULL History export/import passed. The secondary QA-only single-file verifier could not open its read-only WAL mount; it was not counted toward product qualification. | Pass | |
| Restored Linux QA perf harnesses | yes | Fresh app and History stock runs passed, three iterations each, with CSV/JSON and mapping readback. | Pass | |
| Snapshot/export/offline artifact gate | yes | Source and restored HTML/ZIP export and offline rendering passed. After restart, the first usable estimate was measured on the largest QA enclosure. The downloaded byte count matched both exact size headers. The cold SMART timeout is accepted as [#1594](https://github.com/gcs8/truenas-jbod-ui/issues/1594). Private artifacts were not published. | Pass | |
| Snapshot estimate response contract | yes | Compared real HTTP 200 estimates from v0.24.0-rc.3 and this cut using warm and stale synthetic inventory. All 32 baseline fields retained their JSON types, including `inventory_note` as null for warm data and a string for stale fallback. Missing and wrongly typed note controls were rejected. | Pass | |
| Docs/wiki/public-demo gate | yes | Release docs, public contract tests and checked-in demo validation passed. Public demo rebuilding waits for stable. External wiki publication is a separate owner gate. | Pass | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki | Blocked | |
| GHCR publish verification | yes | [Registry receipt](#registry-receipt): exact release workflow, published image and source revision, both version aliases, both SHA aliases, and unchanged stable channel. | Pass | |
| Deployment refresh/sniff tests | yes | [Deployment receipts](#deployment-receipts): both helper deployments and independent reads, 157 API parity rows on the twin retry, 30 API reads on the second install, 42 guarded crawl chunks, resource sampling, and delayed Archive checks. | Pass | |
| Post-release reopen | yes | Final release validation must precede reopen. | Blocked | |

## Published prerelease

The annotated tag for the [v0.24.0-rc.4 prerelease](https://github.com/gcs8/truenas-jbod-ui/releases/tag/v0.24.0-rc.4) resolves to
`012790b5637d9db199e388f767627dadc68c948a`. Exact-main [CI Preflight](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46498124272)
and [CodeQL](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46498124293) passed.
This is not the final v0.24.0 release. Production, the external wiki, and the public demo were not changed.

### Registry receipt

[Publish GHCR Image](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46501818638) passed for source revision `012790b5637d9db199e388f767627dadc68c948a`.
Published image: `ghcr.io/gcs8/truenas-jbod-ui@sha256:b9b0486441e93c389d2fbd4d8b8f2a1078eb97a41dd92c5de87c68c52a36d75f`.

| Alias | Observed index digest | Verification time |
| --- | --- | --- |
| `dev` | `sha256:b9b0486441e93c389d2fbd4d8b8f2a1078eb97a41dd92c5de87c68c52a36d75f` | 2026-11-30 03:04:13 PM ET |
| `0.24.0-rc.4` | `sha256:b9b0486441e93c389d2fbd4d8b8f2a1078eb97a41dd92c5de87c68c52a36d75f` | 2026-11-30 03:04:13 PM ET |
| `v0.24.0-rc.4` | `sha256:b9b0486441e93c389d2fbd4d8b8f2a1078eb97a41dd92c5de87c68c52a36d75f` | 2026-11-30 03:04:13 PM ET |
| `sha-012790b` | `sha256:b9b0486441e93c389d2fbd4d8b8f2a1078eb97a41dd92c5de87c68c52a36d75f` | 2026-11-30 03:04:20 PM ET |
| `sha-012790b5637d9db199e388f767627dadc68c948a` | `sha256:b9b0486441e93c389d2fbd4d8b8f2a1078eb97a41dd92c5de87c68c52a36d75f` | 2026-11-30 03:04:20 PM ET |
| `latest` and `v0.23.1` | `sha256:ad76e6f5076689e5c49b66d535716f6415c6313aeaec59536d76366e70a4b813` | Unchanged from before publication (2026-11-30 02:45:27 PM ET) through the alias readback above |

Before publication, `dev` resolved to `sha256:11d44addbd1506f446dd4e52ceea6dc29a082621c54871af2df9c827f36d2a2d`. The published-image scan
found only the tracked high-severity `libzstd1` advisory ([#1556](https://github.com/gcs8/truenas-jbod-ui/issues/1556)).
The tracked zlib advisory was absent from all configured targets ([#1549](https://github.com/gcs8/truenas-jbod-ui/issues/1549)).

## Deployment receipts

- QA twin: update helper and independent verification both exited 0. Active receipt and checksummed backup verified. The `truenas-jbod-ui` Compose project retained `docker-compose.yml`, profile `history`, and services `enclosure-ui` and `enclosure-history`. Pre-update rollback image: `sha256:11d44addbd1506f446dd4e52ceea6dc29a082621c54871af2df9c827f36d2a2d`. Both running services reported local image ID `sha256:b9b0486441e93c389d2fbd4d8b8f2a1078eb97a41dd92c5de87c68c52a36d75f` directly through Docker inspect, independently of the registry read. Protected inputs and retention matched, health was good, and both restart and cgroup OOM counts stayed at zero before and after the crawl. No rollback was needed. Final readback: 2026-11-30 07:00:49 PM ET.
- Second test install: pinned identity, checksummed backup and SQLite quick check, update helper and independent readback passed. The project used `compose.yaml` and the unchanged `compose.override.yaml`, profiles `history` and `admin`, and services `enclosure-ui`, `enclosure-history` and `enclosure-admin`. Pre-update rollback image: `sha256:11d44addbd1506f446dd4e52ceea6dc29a082621c54871af2df9c827f36d2a2d`. All three services independently reported local image ID `sha256:b9b0486441e93c389d2fbd4d8b8f2a1078eb97a41dd92c5de87c68c52a36d75f`. The first inventory API source read was healthy. Disk retention and 30 read-only API checks passed; there were zero restarts or OOM kills. No rollback was needed. Independent source read: 2026-11-30 03:28:56 PM ET.

## Deployed examination and browser coverage

- The first sweep covered 87 of 89 expected requests. Two enclosure-scoped URLs were not issued after an empty first inventory. The unchanged retry matched all 157 requests against the original reference (114 HTTP 200 and 43 expected HTTP 422). Both release tags exhibit the same degraded cold-read behavior under an unsuccessful collection in controlled tests ([#1596](https://github.com/gcs8/truenas-jbod-ui/issues/1596)); that does not establish the exact trigger on the twin. A separate startup inventory 503 is retained; the retry and interim crawl log check had no blocking failures. Two existing key metadata notices were retained separately; no permissions changed.
- The deployed read-only crawl accepted 42/42 chunks, 26 retained and 16 freshly run after a classification stop, with Admin last. Exact shipped crawler and Playwright 1.64.1; no private browser observer, admitted write, LED action, guard block or route error. It captured 1,021 state records and 1,832 screenshots (458 at 390 px, 458 at 1600 px, 458 at 1920 px, 458 at 3840 px).
- Known findings: 168 under [#1103](https://github.com/gcs8/truenas-jbod-ui/issues/1103), 127 under [#1110](https://github.com/gcs8/truenas-jbod-ui/issues/1110), and 3 under [#1597](https://github.com/gcs8/truenas-jbod-ui/issues/1597). The raw crawler counted 19 unclassified errors. Of these, 16 matched the exact axe `label-content-name-mismatch` rule on a `button.slot-tile[data-slot]`, independent of selector wording. The other three were 30-second settlement timeouts for `GET /api/admin/history/orphaned`, only in the Admin chunk. The server returned HTTP 200 for all three after one shared cold scan, a latency pattern present in rc.3. Admin's native exit remained 1; the owner accepted the retained chunk offline without rerunning it. After those two scoped rulings, no unknown findings remained. The two-clock SMART exception ([#1594](https://github.com/gcs8/truenas-jbod-ui/issues/1594)) was available but not used in the deployed crawl.
- Eight deployed Topology screenshots reviewed at 1600 and 3840 px, including the default and fitted/pinned views. Only the known top-edge label clipping ([#1595](https://github.com/gcs8/truenas-jbod-ui/issues/1595)) was accepted. The wiring disclosure and separation of warning/critical rows verified [#1561](https://github.com/gcs8/truenas-jbod-ui/issues/1561). The captures did not exercise the error-log timestamp in [#1562](https://github.com/gcs8/truenas-jbod-ui/issues/1562).
- Deployment and both crawl observation windows passed delayed idle Archive checks with unchanged alerts and failed-alert mail, and no persistent new sessions under the session gate. Independent Docker/cgroup counters stayed unchanged; both retained and resumed resource windows supplied nonempty samples. One earlier empty sampler output was a rejected harness attempt, not counted as a pass.
- 21 issue notices verified; [#1549](https://github.com/gcs8/truenas-jbod-ui/issues/1549), [#1561](https://github.com/gcs8/truenas-jbod-ui/issues/1561) closed. Other shipped fixes remained open where the deployed examination did not cover the original condition. No final validation or release reopen is claimed while external wiki publication is pending.
