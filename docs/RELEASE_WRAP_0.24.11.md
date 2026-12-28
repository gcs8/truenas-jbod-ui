# Release wrap: v0.24.11

Prepared: December 28, 2026 (draft)

Release mode: full
Previous release tag: `v0.24.10`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

**Draft source freeze only.** The first freeze, #2176, failed the read-only test on a real TrueNAS CORE system: History missed the temperatures and the hourly values of its NVMe disks. #2182 fixes that. The second freeze starts at `main` on `ec62d34b3e2c5cf478d6bc624f512d01ee6e2525`. No release commit, tag, image or deployment yet. First-install instructions stay on v0.24.10 until publication.

Changelog coverage: pass (10 PRs)

## Scope

Since `v0.24.10` (`6b10d9701ae60e99438532b67d96a72890118e6b`), 13 pull requests reached `main`. Ten supplied entries for `## v0.24.11 - 2026-12-28`. The other three are `no-changelog`: #2163 and #2164 recorded v0.24.10 publication and deployment, #2176 was the first freeze.

- #2161 and #2162: bay colours follow reported health and dated SMART results on the main page, saved views, Storage Fabric and offline copies. An occupied bay with no health report still counts.
- #2167 and #2168: a failed read no longer erases the last SMART result. CORE reads NVMe health through the API. The page shows the reason for a failed read and updates in place. Locate lights need not wait for a saved view's SMART reads.
- #2182: the slow self-test list of TrueNAS no longer belongs to ordinary reads, History keeps CORE temperatures when SMART fails, and every shelf of a system stays current.
- #2174: new BMC-only systems can use fixed bay numbers. Existing systems keep their numbering and warn when disks can shift on the drawing.
- #2169: new encrypted Full backup schedules in Admin include keys and trust files. Existing schedules require an explicit choice to include them.
- #2170: the scheduler checks the destination folder again for each operation and refuses a second spelling of the same folder.
- #2171 and #2159: Admin names unusable address settings and lets you correct them. Long addresses wrap in notices and red buttons stay red on the main page.

## Open points

- This second freeze (including #2182) has not been verified on real hardware yet. The checks described in the merged pull requests used simulated systems, browser fixtures and test folders. They do not qualify this release.
- See [release notes](RELEASE_NOTES_0.24.11.md) for the rollback steps and known limits (#2172, #2173, #2175). Confirm the CORE NVMe result through an hourly History pass (#2165).
- The final wiki check can fail after the first-install pages advance past the tagged version (#2166). Verify both versions separately and keep the final gate open until resolved.

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | Second draft freeze on `release/v0.24.11-refreeze` from `main` at `ec62d34b3e2c5cf478d6bc624f512d01ee6e2525` with version at 0.24.11 and #2182 fragments collected; pending final CI, peer review, and merge into `main`. | Blocked | |
| Python unit and syntax gates | yes | Pending `scripts/dev_check.py --full`, targeted tests, full CI preflight (3.12 and 3.14), CodeQL, and Windows portable run on the merged freeze commit. | Blocked | |
| JavaScript syntax gates | yes | Pending full CI JS syntax, npm lock, Node unit tests, and topology mutation checks on the merged freeze commit. | Blocked | |
| Docker build and health gates | yes | Pending Linux QA build from the freeze commit, OCI revision check, package minimum checks, `/livez`/`/healthz`, and CI upgrade smokes. | Blocked | |
| Optional-sidecar runtime matrix | yes | Pending Linux QA eight-variant Compose runtime matrix and hosted disposable fixture run on the freeze commit. | Blocked | |
| Full Playwright/browser gates | yes | Pending CI fixture/Admin browser specs, restored offline/live-read-only browser specs, and full UI crawl with comparison to v0.24.10 and review at native resolution. | Blocked | |
| Feature-specific live API/UI gates | yes | Pending read-only checks of bay colours, dates and an hourly CORE NVMe History pass. On disposable systems check BMC gaps, Admin addresses, remounted backup folders and the update from v0.24.10 and back. | Blocked | |
| Local release perf harnesses | yes | Pending local QA app and History perf harness runs (three iterations each) on the freeze image. | Blocked | |
| Linux QA restore gate | yes | Pending separate default `tar.zst` and explicit `7z` encrypted FULL restore receipts on the Linux QA host without outside network, plus read-only checks after restore. Separately restore scheduled copies with and without keys into empty installations. | Blocked | |
| Restored Linux QA perf harnesses | yes | Pending restored Linux QA app and History perf harness runs after live History collection settles. | Blocked | |
| Snapshot/export/offline artifact gate | yes | Pending Auto and forced ZIP snapshot export estimate, download, and offline Chromium smoke on the restored Linux QA stack. | Blocked | |
| Docs/wiki/public-demo gate | yes | Draft notes, wrap, wiki, and changelog collected; pending source diff and privacy checks, public demo rebuild from the merged freeze commit, pinned screenshot capture, pixel review, and strict `--public-demo-only` pass. | Blocked | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki, public demo | Blocked | |
| GHCR publish verification | yes | Pending tag `v0.24.11`, GitHub release creation, and `Publish GHCR Image` digest convergence for `v0.24.11`, `0.24.11`, and `latest`. | Blocked | |
| Deployment refresh/sniff tests | yes | Pending GHCR publication, deployment receipts, fresh verified encrypted FULL backup, rollback details and authorized health checks after rollout. | Blocked | |
| Post-release reopen | yes | Pending post-publish closeout PR updating first-install pins to `v0.24.11` and completing final wrap validation. | Blocked | |

## Version

v0.24.11 is a patch release. The History database schema is unchanged. The older scheduler rejects `backups.full.include_keys`. The older app ignores `first_bmc_bay_number`. Do not rely on the drawing after switching versions without restoring the old settings.
