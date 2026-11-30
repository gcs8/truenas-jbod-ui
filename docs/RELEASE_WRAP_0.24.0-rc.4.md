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

Qualification outcome: **Blocked** until the required checks finish.

Changelog coverage: pass (21 PRs)

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | Release metadata cut, changelog coverage and prerelease tag resolution pending verification. | Blocked | |
| Python unit and syntax gates | yes | Exact-cut full source checks pending. | Blocked | |
| JavaScript syntax gates | yes | Exact-cut syntax and unit checks pending. | Blocked | |
| Docker build and health gates | yes | Exact-cut candidate build, package scan, runtime health and recovery pending. | Blocked | |
| Optional-sidecar runtime matrix | yes | All eight Compose variants pending. | Blocked | |
| Full Playwright/browser gates | yes | Fixture, Admin and demo specs, full read-only crawl and real-data visual checks pending. | Blocked | |
| Feature-specific live API/UI gates | yes | Disposable CORE, read-only membership comparison, feature controllers and census verification pending. | Blocked | |
| Local release perf harnesses | yes | Stock app and History performance runs pending. | Blocked | |
| Linux QA restore gate | yes | Fresh `tar.zst` and explicit `7z` FULL round trips, legacy live restore and History full backup export and import pending. | Blocked | |
| Restored Linux QA perf harnesses | yes | Stock restored app and History performance runs pending. | Blocked | |
| Snapshot/export/offline artifact gate | yes | HTML and ZIP export and offline rendering, cold estimate and exact download size checks pending. | Blocked | |
| Docs/wiki/public-demo gate | yes | Release docs and public artifact checks pending. Public demo deferred: prerelease. | Blocked | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki | Blocked | |
| GHCR publish verification | yes | Registry publication is outside phase A. | Blocked | |
| Deployment refresh/sniff tests | yes | Deployment is outside phase A. | Blocked | |
| Post-release reopen | yes | Final release validation must precede reopen. | Blocked | |
