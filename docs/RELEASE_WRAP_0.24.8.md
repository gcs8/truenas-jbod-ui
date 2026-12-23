# Release wrap: v0.24.8

Not released. This is the pre-tag draft. **Do not tag from it.** The fixes for [#2073](https://github.com/gcs8/truenas-jbod-ui/issues/2073) and [#2074](https://github.com/gcs8/truenas-jbod-ui/issues/2074) (#2082) and for [#2075](https://github.com/gcs8/truenas-jbod-ui/issues/2075) (#2092) are on `main` but not in this branch yet. [#2096](https://github.com/gcs8/truenas-jbod-ui/issues/2096) is still to be fixed. Every gate that binds to the release source runs once on the final commit.

Release mode: full
Previous release tag: `v0.24.7`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

- Release commit and tag: pending
- Pre-freeze base: `4ddb546c5e4618678e78d33497bb0bb2cd0a2066`, 52 changes after v0.24.7
- Image reference, source revision, rollback digest, running image IDs, Compose contract, health, restart and rollback evidence: pending, recorded after publication

Changelog coverage of the final section is recorded here once the fragments are collected. The preview against `4ddb546c` covered 46 pull requests. The other six carry `dependencies` (#1790, #1886, #1920) or `no-changelog` (#1923, #1929, #1931).

## Version

v0.24.8 is a patch release. The repository has no written rule for minor and patch numbers. None of the 52 changes carries `breaking` or `enhancement`, no fragment is `added` or `breaking`, and there are no new endpoints, required settings or down-migrations. The design documents reserve 0.25 for the MCP server and the SSH key library. Earlier 0.24 patch releases also tightened setup and changed what operators see.

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | Branch `release/v0.24.8-prep` from `4ddb546c`. The version is 0.24.8 in the application and the three npm fields. [Release notes](RELEASE_NOTES_0.24.8.md) written. Waiting for the final `main`, then for the collected changelog and its coverage line. | Blocked | |
| Python unit and syntax gates | yes | [CI on `4ddb546c`](https://github.com/gcs8/truenas-jbod-ui/actions/runs/51133879756) passed. `dev_check.py --full` and the Windows portable suite run on the final commit. | Blocked | |
| JavaScript syntax gates | yes | Passed in the same CI run. Repeats on the final commit. | Blocked | |
| Docker build and health gates | yes | Not run on a final commit. | Blocked | |
| Optional-sidecar runtime matrix | yes | Not run on a final commit. | Blocked | |
| Full Playwright/browser gates | yes | Not run on a final commit. An early synthetic crawl looked for regressions only and is not release evidence. | Blocked | |
| Feature-specific live API/UI gates | yes | Not run. Needs the restored QA stack. | Blocked | |
| Local release perf harnesses | yes | Not run on a final commit. | Blocked | |
| Linux QA restore gate | yes | Not run. Needs the QA host. | Blocked | |
| Restored Linux QA perf harnesses | yes | Not run. Needs the restored QA stack. | Blocked | |
| Snapshot/export/offline artifact gate | yes | Not run on a final commit. | Blocked | |
| Docs/wiki/public-demo gate | yes | Source review of the wiki and docs is under way. The demo and its pixel review follow the source freeze. | Blocked | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki, public demo | Blocked | |
| GHCR publish verification | yes | Follows the tag. | Blocked | |
| Deployment refresh/sniff tests | yes | Follows the image. | Blocked | |
| Post-release reopen | yes | Follows the deployments. | Blocked | |

## Not tested on real hardware

The evidence so far is synthetic. The locate light changes (#2062, #2031), certificate pinning (#1949), account setup (#2023, #1946, #1947) and the QuantaStor, ESXi and BMC changes (#1930, #1941, #1975) have not run against real systems. The live-read-only restore can cover reading. It doesn't press a light, set up an account or turn on pinning.

## Known deviations

- The checklist's `gh pr list --limit 1000` no longer returns every merged pull request, because there are more than 1,000. The missing ones are the oldest and predate v0.24.7, so coverage for this release is not affected. A run with a higher limit gave the same result.
