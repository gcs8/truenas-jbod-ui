# Release wrap: v0.24.0-rc.5

Date: `2026-12-01`

Release mode: full
Previous release tag: `v0.24.0-rc.4`

## Scope

Release branch: `release/v0.24.0-rc.5`.
Base: `main` at `47cb7df1d586c0388556c6283c63c4b9b78edc4f`.
This wrap starts with the pre-publish gates blocked pending fresh evidence. No
qualification carries forward from rc.4. See `docs/RELEASE_CHECKLIST.md` for
prerelease requirements. The tag, publication and deployment are outside Phase A.

Changelog coverage: pass (6 PRs)

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | Awaiting exact-head qualification. | Blocked | |
| Python unit and syntax gates | yes | Awaiting full native source and CI. | Blocked | |
| JavaScript syntax gates | yes | Awaiting full native source and CI. | Blocked | |
| Docker build and health gates | yes | Awaiting standard and restrictive checkout builds, readability, identity, scan and health. | Blocked | |
| Optional-sidecar runtime matrix | yes | Awaiting all eight variants. | Blocked | |
| Full Playwright/browser gates | yes | Awaiting fixture, Admin and demo suites, full read-only crawl and native visual review. | Blocked | |
| Feature-specific live API/UI gates | yes | Awaiting disposable CORE checks, read-only membership and load observations, live feature checks, census and end-of-hold parity. | Blocked | |
| Local release perf harnesses | yes | Awaiting application and History runs. | Blocked | |
| Linux QA restore gate | yes | Awaiting FULL tar.zst and 7z round trips, legacy live restore and restored-copy History round trip. | Blocked | |
| Restored Linux QA perf harnesses | yes | Awaiting stock application and History runs. | Blocked | |
| Snapshot/export/offline artifact gate | yes | Awaiting cold estimate, exact download size and offline HTML and ZIP render. | Blocked | |
| Snapshot estimate response contract | yes | Awaiting comparison with rc.4 field names and JSON types. | Blocked | |
| Cold inventory and History continuity | yes | Awaiting first reads, controlled unreachable-source test, failed-attempt count and healthy History readback. | Blocked | |
| Cold SMART batch | yes | Awaiting first batch and bounded retry evidence. | Blocked | |
| Admin orphaned History | yes | Awaiting initial counting response, exact final list and purge preview. | Blocked | |
| Topology viewport and first row | yes | Awaiting Fit and Actual size review on two real-data families at 1600 and 3840 px. | Blocked | |
| Docs/wiki/public-demo gate | yes | Awaiting document, privacy and checked-in demo checks; public demo deferred: prerelease. | Blocked | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki | Blocked | |
| GHCR publish verification | yes | Not yet published. | Blocked | |
| Deployment refresh/sniff tests | yes | Not yet deployed. | Blocked | |
| Post-release reopen | yes | Final validation must precede reopen. | Blocked | |
