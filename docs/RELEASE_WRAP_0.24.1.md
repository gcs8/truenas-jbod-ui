# Release wrap: v0.24.1

Date: `2026-12-03`

Release mode: full
Previous release tag: `v0.24.0`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

Release branch: `release/v0.24.1`. Original base: `b1139c68d9b0ad8fa26c50fa28ddb311ec16c466`.
Recut base: `0ee9f26bb31f9c0c8d89fde3e2ff3c0b7fd95d25`. Release source: `cfa5be00098425f8c8dc8bcff30b2ac3179c6f5d`. Planned tag: `v0.24.1`.
The release must use a merge commit so the public demo's recorded source remains reachable. No tag or release has been published.

Changelog coverage: pass (36 PRs)

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | The initial cut was at 9:05 PM ET. The recut includes the offline Fabric update and setup builder after both merged. Fragments were collected by tooling; earlier release sections are unchanged. Refs #1664, #1671, #1674. | Pass | |
| Python unit and syntax gates | yes | Both hosted Python compile and unittest matrices passed. The local full and release-targeted selectors still lack final receipts. | Blocked | |
| JavaScript syntax gates | yes | [CI Preflight](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47255445324) passed JavaScript syntax and npm lock checks. Setup builder, private archive manifest, and installer tests also passed. | Pass | |
| Docker build and health gates | yes | The candidate image and version were verified. Production, image-only upgrade, and hardened upgrade smoke passed in CI. The local Compose build and readback are not yet verified. | Blocked | |
| Optional-sidecar runtime matrix | yes | All eight [disposable fixture variants](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47255445454) passed, including persistence, setup, scheduler, and journal checks. The separately specified local Docker run is not yet verified. | Blocked | |
| Full Playwright/browser gates | yes | All four fixture browser jobs and the admin clean-room browser job passed in [CI Preflight](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47255445324). The live browser smoke is not yet verified. | Blocked | |
| Feature-specific live API/UI gates | yes | The release candidate has not been exercised against the required live platform views. No live deployment was changed. | Blocked | |
| Local release perf harnesses | yes | On the candidate image, the application and History harnesses passed nine and four workflows respectively, three iterations each. The synthetic source was ready and the collector had completed a successful cycle before timing. JSON, Markdown, and CSV trails were retained. | Pass | |
| Linux QA restore gate | yes | Both real-size encrypted FULL round trips passed in the offline image drill below. The separately required Docker restore through the admin API, service restart, and browser readback have not run. | Blocked | |
| Restored Linux QA perf harnesses | yes | Three-iteration application and history trails on a restored Linux QA stack still pending. | Blocked | |
| Snapshot/export/offline artifact gate | yes | Snapshot estimate and alternate packaging from a restored stack still pending. | Blocked | |
| Windows portable suite | yes | The native Python phase at `96e5c0a8` ran 1,501 tests, with 30 skips and no failures. The full wrapper was stopped in two POSIX crawler fixtures, diagnosed below; the Linux JavaScript job ran both. | Pass | |
| Docs/wiki/public-demo gate | yes | [Capture run](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47254770098) reproduced both PNGs byte-for-byte. The maintainer passed both [exact images](PUBLIC_SCREENSHOT_REVIEW.md) on December 3 at about 10:20 PM ET. The setup link is readable and has a keyboard focus style. Both controller groups keep uncaptured expander and enclosure details unread. | Pass | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki, public demo | Blocked | |
| GHCR publish verification | yes | Requires the release workflow and immutable digest readback after the tag is published. | Blocked | |
| Deployment refresh/sniff tests | yes | Requires GHCR publication, rollback preflight and runtime readback for both the live installation and the additional test installation. Neither installation has been changed. | Blocked | |
| Post-release reopen | yes | Requires publication and disposition of both deployment sniff tests. | Blocked | |

### Local performance replay

The first offline run recorded one `source_unreachable` error while History read inventory during concurrent startup. The fixture was present, but the UI was not yet ready. The v0.24.0 qualification used reachable sources and treated earlier egress-blocked timings as non-comparable; it did not count this error as a pass. With the same candidate image and fixture, waiting for UI inventory before starting History produced a clean collector cycle and zero background failures. Both stock harnesses then passed; listener and scratch cleanup were verified. The native replay exit was `0` with both pass markers. The background wrapper's login-shell exit is not authoritative in this environment.

### Windows scope

The Windows portable Python selection covers 66 modules. The 30 unittest skips retain all 28 from v0.24.0 and add two released-history migration cases that require POSIX `flock`. The source plan excludes the POSIX history/backup import graph, POSIX filesystem and identity assertions, sub-200 ms event-loop timing, Bash-only checks, Linux mutation-runner self-tests, the Linux singleton trial, and the POSIX-only performance baseline.

The Windows `--full` attempt reached the shared `npm run test:unit` stage. Two crawler fixtures stalled before arming their synthetic LED watchdog; terminating the hung test tree produced native exit `1`. Both exact fixture cases reproduced `child never armed` on Windows. The Windows control reproduced `EPERM` in the crawler ledger's directory `fsync`, and Windows lacks `SIGSTOP`. These are POSIX crawler harness prerequisites, not shipped Windows product failures. Both fixtures executed successfully in the Linux JavaScript job. The Windows Python result does not qualify the full Windows wrapper or POSIX contracts.

### Real-size offline FULL backup and restore

Both encrypted schema-v2 round trips passed on v0.24.1, using the [candidate image build](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47254853891) from the release source above. The image was exported for QA only. The runtime had no network access outside its own loopback. Each archive expanded to 6.92 GiB; the largest history member was 6.18 GiB. Both a default `tar.zst` export and an explicit `7z` export passed inspection and restored into separate destinations. File hashes, ordered SQLite row hashes, and aggregate counts matched after reopen for both formats. Each format has a separate restricted receipt. Both archives, both restore destinations, and all drill scratch were removed and verified absent. No live installation was used. Refs #1674.

## Post-publish deployment targets

| Target | Result | Evidence needed |
| --- | --- | --- |
| Live installation | Blocked | Exact published digest and Compose contract, verified rollback baseline, service and UI/History readback, restart counts, and scoped log/sniff results. |
| Additional test installation | Blocked | Exact published digest and Compose contract, verified rollback baseline, and UI/History/Admin health and browser smoke. |
