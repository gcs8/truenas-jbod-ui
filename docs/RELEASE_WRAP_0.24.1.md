# Release wrap: v0.24.1

Date: `2026-12-03`

Release mode: full
Previous release tag: `v0.24.0`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

Release branch: `release/v0.24.1`. Original base: `b1139c68d9b0ad8fa26c50fa28ddb311ec16c466`.
The recut includes `68a8274bd56f2d6ab2b19dbcd078a74d9ab123d8`. Release source: `c504dda82ea919ffa8bbdf3b69158cc896c971c3`. Planned tag: `v0.24.1`.
The release must use a merge commit so the public demo's recorded source remains reachable. No tag or release has been published.

Changelog coverage: pass (35 PRs)

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | The initial cut was at 9:05 PM ET. The recut includes the offline Fabric update and setup builder after both merged. Fragments were collected by tooling; earlier release sections are unchanged. Refs #1664, #1671, #1674. | Pass | |
| Python unit and syntax gates | yes | Exact release-head source checks still pending. | Blocked | |
| JavaScript syntax gates | yes | Exact release-head source checks still pending. | Blocked | |
| Docker build and health gates | yes | Disposable image build and image version readback passed; release PR container smoke and upgrade smoke still pending. | Blocked | |
| Optional-sidecar runtime matrix | yes | Release PR fixture matrix still pending. | Blocked | |
| Full Playwright/browser gates | yes | Fixture browser checks and full candidate state coverage still pending. | Blocked | |
| Feature-specific live API/UI gates | yes | The release candidate has not been exercised against the required live platform views. No live deployment was changed. | Blocked | |
| Local release perf harnesses | yes | Three-iteration application and history trails still pending. | Blocked | |
| Linux QA restore gate | yes | The isolated release-image study has passed its small control. Real-size encrypted default and explicit-format rounds and private restore-stack checks are not yet verified. | Blocked | |
| Restored Linux QA perf harnesses | yes | Three-iteration application and history trails on a restored Linux QA stack still pending. | Blocked | |
| Snapshot/export/offline artifact gate | yes | Snapshot estimate and alternate packaging from a restored stack still pending. | Blocked | |
| Windows portable suite | yes | Native portable source check still pending. | Blocked | |
| Docs/wiki/public-demo gate | yes | [Capture run](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47251201079) reproduced both PNGs byte-for-byte. The maintainer approved the [exact pixels](PUBLIC_SCREENSHOT_REVIEW.md) on December 3 at about 9:55 PM ET. Both controller groups keep uncaptured expander and enclosure details unread. Source, privacy and browser receipts are being reconciled. | Blocked | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki, public demo | Blocked | |
| GHCR publish verification | yes | Requires the release workflow and immutable digest readback after the tag is published. | Blocked | |
| Deployment refresh/sniff tests | yes | Requires GHCR publication, rollback preflight and runtime readback for both the live installation and the additional test installation. Neither installation has been changed. | Blocked | |
| Post-release reopen | yes | Requires publication and disposition of both deployment sniff tests. | Blocked | |

## Post-publish deployment targets

| Target | Result | Evidence needed |
| --- | --- | --- |
| Live installation | Blocked | Exact published digest and Compose contract, verified rollback baseline, service and UI/History readback, restart counts, and scoped log/sniff results. |
| Additional test installation | Blocked | Exact published digest and Compose contract, verified rollback baseline, and UI/History/Admin health and browser smoke. |
