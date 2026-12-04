# Release wrap: v0.24.1

Date: `2026-12-03`

Release mode: full
Previous release tag: `v0.24.0`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

Release branch: `release/v0.24.1`. Original base: `b1139c68d9b0ad8fa26c50fa28ddb311ec16c466`.
Prior recut base: `0ee9f26bb31f9c0c8d89fde3e2ff3c0b7fd95d25`. Qualified image source: `cfa5be00098425f8c8dc8bcff30b2ac3179c6f5d`. Updated base: `5eef986e52cbb19cdcdcf745ed4eeaf1ef7e7d3c`. Planned tag: `v0.24.1`.
The release must use a merge commit so the public demo's recorded source remains reachable. No tag or release has been published.

Changelog coverage: pass (40 PRs)

## Late additions and requalification

CI now installs from the hash-locked dependency list, source installs pin the compatible telemetry API, the setup installer creates its private unpack directory before extraction, and the demo releases Topology when Storage Fabric is hidden. Refs #1694, #1695, #1684, #1685.

Compared with the qualified image source, the Docker context changed in two front-end scripts, the setup-builder model, and the two runtime dependency manifests. The image copies the two Storage Fabric scripts and both manifests, but does not copy the setup-builder model. The source requirements added a telemetry API pin; the lock changed only in comments. Installed versions and hashes, the image build instructions, and backend Python are unchanged.

The restore, performance, snapshot, and test-installation gates stand on their original image receipts. Requalification is limited to the affected Topology and demo behavior, demo artifact and screenshots, setup builder, exact-head CI, and the Windows portable suite because two Python CI test modules changed.

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | The initial cut was at 9:05 PM ET. The recut includes the offline Fabric update and setup builder after both merged. Fragments were collected by tooling; earlier release sections are unchanged. Refs #1664, #1671, #1674. | Pass | |
| Python unit and syntax gates | yes | [Python 3.12](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47261059647/job/144803284823) and [Python 3.14](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47261059647/job/144803284957) CI passed at `5bdf15a1`. The release-targeted run at `96e5c0a8` passed all 2,241 tests. Local full gate: Pass with one environment-only meter deviation, detailed below. Refs #1679. | Pass | |
| JavaScript syntax gates | yes | [CI Preflight](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47255445324) passed JavaScript syntax and npm lock checks. Setup builder, private archive manifest, and installer tests also passed. | Pass | |
| Docker build and health gates | yes | Production, image-only upgrade, and hardened upgrade smoke passed in CI. A separate local Compose build from `cfa5be00` and network-disabled runtime smoke passed on `sha256:8e2e0edcfb58772d8fe928cfff3c722440282f481f38c4e834f9c915dd0d1d7f`. The first smoke exited before health. A container-level read check showed the fixture was unreadable to the runtime user; a byte-identical bind with CI-equivalent read access passed startup, health, and cleanup. | Pass | |
| Optional-sidecar runtime matrix | yes | All eight [hosted fixture variants](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47255445454) passed. The local digest-pinned Docker matrix also passed all eight: five alias and mapping cycles, two journal reads, and the initial setup and scheduler checks. Its runtime root was removed and its Compose resources were verified absent. | Pass | |
| Full Playwright/browser gates | yes | All four fixture browser jobs and the admin clean-room browser job passed in [CI Preflight](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47261059647). The restored offline browser and admin checks passed on the default `tar.zst`, explicit `7z` and live-restore stacks: 17 passed and one skipped each, with a bounded `Retry-After` required on unavailable inventory. On the final live-read-only restore, the live smoke passed 16 tests and skipped two conditional checks. The History refresh-action check needs a History URL that the stock restore controller does not pass. The auto-refresh timing check needs UI perf timing, which the restored configuration disables. The earlier live failure is explained under Docker restore attempts. Refs #1624, #1629. | Pass | |
| Feature-specific live API/UI gates | yes | On the restored live-read-only stack, the live smoke covered the ESXi view, system and enclosure switching, the full system and enclosure sweep, storage views, boot-device cards, snapshot-backed and top-loader chassis, and the export dialog. A read-only API readback of all eight configured systems covered CORE, SCALE, Linux, QuantaStor and ESXi. Every system and enclosure inventory, storage-view and Storage Fabric read returned 200. Successful inventory carried no `Retry-After`, and CORE reported its multipath provider read. History status, the History overview, Admin runtime and Admin state answered. The readback used cached reads only and made no writes. No live deployment was changed. Refs #1624, #1628, #1629. | Pass | |
| Local release perf harnesses | yes | On the candidate image, the application and History harnesses passed nine and four workflows respectively, three iterations each. The synthetic source was ready and the collector had completed a successful cycle before timing. JSON, Markdown, and CSV trails were retained. | Pass | |
| Linux QA restore gate | yes | Both real-size encrypted FULL round trips passed in the offline image drill below. On the local candidate image from `cfa5be00`, separate encrypted default `tar.zst` and explicit `7z` Docker restores passed through the disposable Admin API. Each run covered inspection of the observed format and `0.24.0-rc.5` export source, import, restart survival, aggregate counts, and browser and History readback. Cleanup was verified. A separate live-read-only restore of a `0.22.2` `7z` backup also passed import, restart survival, count reconciliation and live History collection. Each receipt is retained privately. | Pass | |
| Restored Linux QA perf harnesses | yes | On the restored live-read-only stack, the stock application harness ran nine workflows and the History harness ran four, three iterations each. They used the `release-candidate-linux-qa-restore` and `release-candidate-history-linux-qa-restore` labels, and CSV, JSON and Markdown trails were retained. The application run skipped only the mapping import round trip, which the runtime matrix covers. The harnesses ran serially, after the History collector pass. | Pass | |
| Snapshot/export/offline artifact gate | yes | Against the restored live-read-only UI, a redacted snapshot estimate matched the downloaded bytes and both size headers for Auto and for forced ZIP packaging. Both exported HTML files opened offline in Chromium with no external request and no page error. | Pass | |
| Windows portable suite | yes | At `593373c7`, the native portable run exited `0` with a clean checkout at 10:40 PM ET. It ran 1,501 tests with 30 skips and no failures. Rerun pending for the changed CI test modules. | Blocked | |
| Docs/wiki/public-demo gate | yes | The [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47433688774) reproduced both PNGs byte-for-byte on the rebuilt demo. The maintainer [passed both exact images](PUBLIC_SCREENSHOT_REVIEW.md) on December 4. The overview shows v0.24.1, a readable setup link, and unread expander and SES details. History shows rendered charts and counters with no visible errors or private identifiers. | Pass | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki, public demo | Blocked | |
| GHCR publish verification | yes | Post-publish: requires the release workflow and immutable digest readback after the tag is published. | Blocked | |
| Deployment refresh/sniff tests | yes | Post-publish: requires GHCR publication, rollback preflight and runtime readback for both the live installation and the additional test installation. Neither installation has adopted this release. | Blocked | |
| Post-release reopen | yes | Post-publish: requires publication and disposition of both deployment sniff tests. | Blocked | |

### Local full-suite deviation

Linux `dev_check --full` at `96e5c0a8` ran 7,542 Python tests and exited `1` with nine skips and one failure. The only failure was the StorCLI virtual-drive meter: 216 traced Python lines instead of 214 under CPython 3.12.3. The parser result and both regex work measures matched. The same assertion failed on `main` and `v0.24.0` under that interpreter; both tests in the class passed in the network-disabled candidate image under CPython 3.12.16. The non-wrap diff from `96e5c0a8` to `5bdf15a1` is empty. This is an accepted test portability deviation, not a native full-suite success. Refs #1679.

### Docker restore attempts

The encrypted default-format archive passed Admin inspection and import and the disposable stack restarted. The browser reported 16 passed, one skipped, and one failed: the first inventory page expected HTTP 200 but returned HTTP 503 with `Inventory unavailable` and `TrueNAS API could not be reached.` This is the same egress-blocked browser mismatch the preceding release handled with a separate offline assertion. The first attempt did not pass overall. The disposable runtime was removed; the original installation recovered on the same image and its parked state and protected configuration matched byte-for-byte. No live deployment adopted the candidate.

The retry kept the restore and egress fence unchanged and used the preceding release's offline browser assertion. Inspect, import and restart passed again. Browser verification stopped at `expect(response.headers()["retry-after"]).toBeUndefined()` because the response contained `Retry-After: 10`. Unavailable inventory can now carry a retry hint. No failed import or data corruption was observed, but the browser gate remains blocked and there was no third attempt. The disposable resources were removed and the original services recovered with the same image, zero restarts, and matching parked data and configuration hashes. Refs #1624.

The third run replaced that assertion with the #1624 contract: a decimal `Retry-After` from zero through the restored stack's source-cache window, alongside the existing reason, authentication and no-empty-inventory checks. Offline controls rejected missing, malformed and over-limit values. The default `tar.zst` restore passed. The next leg refused to start because the QA port still held `TIME_WAIT` sockets from the previous leg's loopback proxy; no listener remained. The harness now waits for a bound-only check on every QA port before each leg, and names the holder if the wait expires.

The fourth run passed the explicit `7z` restore after that wait. The live-read-only restore imported, restarted and passed its offline browser checks. Its live smoke then stopped: three SSH-backed systems reported `inventory_discovery_unavailable` because their host keys were absent from the restored read-only known-hosts file. The candidate refused to learn keys on a read-only mount and reported the systems as unavailable rather than empty, as #1629 intends. The predecessor qualification seeded those keys into its disposable runtime, and this run did not. Each of these runs ended with the original services back on the same image, zero restarts, and matching parked data and configuration hashes. QA containers, networks, volumes and listeners were confirmed absent. Refs #1624, #1629.

The fifth run repeated only the live-read-only restore and its follow-up checks. Before the restart-survival step, the harness copied the original installation's existing pinned host keys into the disposable runtime, keyed to each SSH system in the restored configuration. It learned nothing and never used accept-new. Three missing entries were added and the rest already matched. The run passed import, restart survival, the live smoke, the feature readback, both perf trails and the snapshot exports. The restored known-hosts files were byte-identical after the run, so no key was learned. On one HA storage system, an SSH address from the older configuration presented a key that differed from its pin, and the candidate refused it as intended. That system's API inventory and views were unaffected. Per-system SSH command failure counts matched the long-running installation. The original services recovered with the same image, zero restarts and matching parked data and configuration hashes. No QA resource remained.

### Local performance replay

The first offline run recorded one `source_unreachable` error while History read inventory during concurrent startup. The fixture was present, but the UI was not yet ready. The v0.24.0 qualification used reachable sources and treated earlier egress-blocked timings as non-comparable; it did not count this error as a pass. With the same candidate image and fixture, waiting for UI inventory before starting History produced a clean collector cycle and zero background failures. Both stock harnesses then passed; listener and scratch cleanup were verified. The native replay exit was `0` with both pass markers. The background wrapper's login-shell exit is not authoritative in this environment.

### Windows scope

The Windows portable Python selection covers 66 modules. The 30 unittest skips retain all 28 from v0.24.0 and add two released-history migration cases that require POSIX `flock`. The source plan excludes the POSIX history/backup import graph, POSIX filesystem and identity assertions, sub-200 ms event-loop timing, Bash-only checks, Linux mutation-runner self-tests, the Linux singleton trial, and the POSIX-only performance baseline.

At `96e5c0a8` the Windows `--full` attempt reached `npm run test:unit`. Two crawler fixtures stalled before arming their synthetic LED watchdog. The native exit `1` was recorded when the hung test tree was terminated. Both fixture cases reproduced `child never armed` on Windows; the control reproduced `EPERM` in the crawler ledger's directory `fsync`, and Windows lacks `SIGSTOP`. Both cases passed in the Linux JavaScript job. The succeeding run at `593373c7` executed the maintained Windows portable Python selection and returned `0`; it does not qualify the full Windows wrapper or claim POSIX coverage.

### Real-size offline FULL backup and restore

Both encrypted schema-v2 round trips passed on v0.24.1, using the [candidate image build](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47254853891) from the release source above. The image was exported for QA only. The runtime had no network access outside its own loopback. Each archive expanded to 6.92 GiB; the largest history member was 6.18 GiB. Both a default `tar.zst` export and an explicit `7z` export passed inspection and restored into separate destinations. File hashes, ordered SQLite row hashes, and aggregate counts matched after reopen for both formats. Each format has a separate restricted receipt. Both archives, both restore destinations, and all drill scratch were removed and verified absent. No live installation was used. Refs #1674.

## Post-publish deployment targets

| Target | Result | Evidence needed |
| --- | --- | --- |
| Live installation | Blocked | Exact published digest and Compose contract, verified rollback baseline, service and UI/History readback, restart counts, and scoped log/sniff results. |
| Additional test installation | Blocked | Exact published digest and Compose contract, verified rollback baseline, and UI/History/Admin health and browser smoke. |
