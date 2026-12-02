# Release wrap: v0.24.0

Date: `2026-12-01`

Release mode: full
Previous release tag: `v0.24.0-rc.5`

Release branch: `release/v0.24.0`. Base: `b0d5b80d91a10960a0788f4bfb2e2183099b1bb7`.

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | Final cut and shipped-file comparison pending. | Blocked | |
| Python unit and syntax gates | yes | Exact-candidate `dev_check --full` pending. | Blocked | |
| JavaScript syntax gates | yes | Exact-candidate syntax and unit tests pending. | Blocked | |
| Docker build and health gates | yes | Exact-candidate build and scan pending. | Blocked | |
| Optional-sidecar runtime matrix | yes | Carry pending shipped-file comparison. | Blocked | |
| Full Playwright/browser gates | yes | Exact-candidate browser specs pending. | Blocked | |
| Feature-specific live API/UI gates | yes | Carry pending shipped-file comparison. | Blocked | |
| Local release perf harnesses | yes | Carry pending shipped-file comparison. | Blocked | |
| Linux QA restore gate | yes | Carry pending shipped-file comparison. | Blocked | |
| Restored Linux QA perf harnesses | yes | Carry pending shipped-file comparison. | Blocked | |
| Snapshot/export/offline artifact gate | yes | Carry pending shipped-file comparison. | Blocked | |
| Windows portable suite | yes | Exact-candidate Windows run pending. | Blocked | |
| Docs/wiki/public-demo gate | yes | Source diff, public demo rebuild, screenshot review and privacy gates pending. | Blocked | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki, public demo | Blocked | |
| GHCR publish verification | yes | Release tag and image publication pending. | Blocked | |
| Deployment refresh/sniff tests | yes | Stable image refresh, backup, rollback and readback pending. | Blocked | |
| Post-release reopen | yes | Deployment evidence and final validation pending. | Blocked | |

## Predecessor qualification

The [v0.24.0-rc.5 wrap](RELEASE_WRAP_0.24.0-rc.5.md) documents the full prerelease qualification. No live checks are rerun in this release preparation. Carry is conditional on the exact shipped-file comparison.
