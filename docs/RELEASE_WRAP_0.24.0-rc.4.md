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

Phase A qualification passed on the cut. The wrap-only head requires separate
exact-head CI and review. No registry image or deployment was made.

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
| GHCR publish verification | yes | Registry publication is outside phase A. | Blocked | |
| Deployment refresh/sniff tests | yes | Deployment is outside phase A. | Blocked | |
| Post-release reopen | yes | Final release validation must precede reopen. | Blocked | |
