# Release wrap: v0.24.9

Prepared: December 25, 2026 (draft)

Release mode: full
Previous release tag: `v0.24.8`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

Status: **Draft release preparation only.** Prepared on branch `release/v0.24.9-prep` from `main` at `bb88b70a1f858987e93699fde7589ba809754ced`. Version bump, changelog fragment collection, public demo rebuild, screenshots, QA host runs, tag, GHCR publication, and production deployment have not run yet.

Changelog coverage: pass (31 PRs)

On `main` at `bb88b70a1f858987e93699fde7589ba809754ced`, 33 PRs have merged since tag `v0.24.8` (`f2078c3650e14d1ecfbaf2df403c982a9a9d612e`): 31 PRs with changelog fragments, 1 CI PR labelled `no-changelog` (#2118), and 1 v0.24.8 publication closeout PR labelled `no-changelog` (#2111). Once the freeze PR merges, rerun `check_release_changelog_coverage.py` against the final `## v0.24.9 - YYYY-MM-DD` section and update the count above.

## Scope (32 v0.24.9 changes)

All 32 non-closeout changes on `main` since `v0.24.8` (plus #2111, `no-changelog`, which recorded v0.24.8 publication and production update):

- **Security:** #2110 (reliable `Remove disk serial numbers` scrubbing in debug bundles).
- **Features and settings:** #1932 (`UI_READ_ONLY` display mode, `ADMIN_CONFIG_SOURCE=managed`, plain refused-save and proxy errors), #2119 (Admin keeps running by default with `ADMIN_AUTO_STOP_SECONDS=0`, turning certificate pinning off, unsaved-system SSH trust isolation, container-name restore checks, `confirm_unpaused=true`), #2117 (consistent `.env` parsing across services, shared API error shape `ok`/`detail`/`request_id`, `.env.example` cache defaults, backup job `PATH_*` Compose forwarding, `ADMIN_PUBLIC_ORIGIN` link), #2116 (`APP_SSH_CONNECT_WAIT_SECONDS`, safe shared-host SSH reads, clearer SMART and SCALE setup errors, loopback-only Python tests and privacy check).
- **Fixes found by trying all changes together:** #2128 (a full backup made with a lost History no longer counts for retention, a running History shows the loss at once, refusals keep the restore receipt), #2129 (one rule for disk health words, unknown bays in Topology, request slots, hidden BMC views), #2131 (restore onto a file or folder mounted on its own is refused before anything changes; no note is left when the settings folder is read-only).
- **Backups and restore:** #2101 (interrupted-restore notices, History lock-out until repaired, abandoned work-folder cleanup), #2088 (lost-History detection, backup protection, **Start over** flow), #2114 (lost remote target cleanup continuation, unmounted `filesystem` target guard, NFS/ZFS download workspaces, empty files in encrypted `7z`, bounded backup metadata), #2122 (UI `/healthz` `Backup status unavailable` and `truenas_jbod_ui_backup_status_available` metric).
- **History and SMART health:** #2086 (count SMART `FAILED!` and SAS failure predictions as failed disks, `no clear result` label), #2069 (remember failed disks across unread bays and History restarts, `Failed disks` line on History page), #2083 (segmented History newest-row ordering and slow/busy multi-enclosure exports), #2120 (due-reading cadence, 30 s startup lock wait, SQLite <3.43 FULL backups, restart-resilient segmented cleanup deadline, Admin History degraded detail), #2125 (3 s write-lock wait for health checks during collection).
- **Platforms, inventory, and Storage Fabric:** #2079 (TrueNAS busy-slot leak fix and shared concurrent refreshes), #2126 (TrueNAS CORE background SMART waits for running inventory read, no immediate retry of timed-out detail calls), #2089 (QuantaStor partial API handling, unread HA node warnings, owning-node SMART for saved views), #2030 (Proxmox parallel node reads and offline node skipping), #2085 (BMC unread bays as `Unknown`, BMC disk totals, Supermicro BMC web sign-out), #2115 (ESXi BMC bay placement, manual-bay RAID SMART, `esxi-packages` host prep isolation/timeouts, missing StorCLI reporting), #2094 (saved-view isolation, no cached busy SMART answers, no green "No disks" on unreadable hosts), #2090 (Storage Fabric PHY counters, CORE kernel event severity, disk-scoped Fault Evidence, kernel HBA target numbers, second BMC controller), #2091 (Topology fault/path/expander checks, `STORAGE DATA LOADED` chip and red critical count).
- **Admin, setup, scripts, and QA/CI:** #2081 (Admin per-system drive/shelf/layout/secret isolation and System ID copy), #2084 (**Check setup** preflight checks, partial setup rollback on Linux/QuantaStor, SCALE 23.10 keyless account setup), #2080 (`update_immutable_deployment.py` rollback recovery and `prepare_nonroot_bind_mounts.py` `0640` SSH modes and interrupt rollback), #2112 (screen-reader labels and CI browser leg speedup), #2113 (read-only live UI crawler and route-class validation), #2118 (`no-changelog`: Windows portable test list check, PR type labels, coverage floor).

## Open points and known problems

- **No release gates or hardware checks have run on the final commit yet.** Nothing in v0.24.9 is claimed as tested on real hardware.
- **User-facing open issues on GitHub** (verified not closed by the 32 PRs above):
  - Debug bundle scrubbing edge cases remaining after #2110 ([#2121](https://github.com/gcs8/truenas-jbod-ui/issues/2121)).
  - Interrupted segmented-History restore still requires a server command rather than an Admin button ([#2106](https://github.com/gcs8/truenas-jbod-ui/issues/2106)).
  - A file mounted on its own, such as `config.yaml`, still cannot be replaced by a restore; Admin refuses and names it (#2131) ([#2107](https://github.com/gcs8/truenas-jbod-ui/issues/2107)).
  - No UI action yet to clear a remembered failed disk manually, such as after a shelf is permanently removed ([#2104](https://github.com/gcs8/truenas-jbod-ui/issues/2104), [#2071](https://github.com/gcs8/truenas-jbod-ui/issues/2071)).
  - Segmented History restore directly over a damaged database can fail unless History is restarted first ([#2100](https://github.com/gcs8/truenas-jbod-ui/issues/2100)).
  - Open browser page can stay on "Requested enclosure is not available for this system." if the app started before the storage host was up ([#2098](https://github.com/gcs8/truenas-jbod-ui/issues/2098)).
  - Exporting one enclosure with more than 372 bays fails ([#2095](https://github.com/gcs8/truenas-jbod-ui/issues/2095)).
  - Copying a deleted layout in Admin saves with a different bay order ([#2093](https://github.com/gcs8/truenas-jbod-ui/issues/2093)).
  - No locate-light notice on Supermicro BMC when TrueNAS and the shelf disagree on a bay ([#2078](https://github.com/gcs8/truenas-jbod-ui/issues/2078)).
  - Health stays OK when a full backup turns out to be damaged ([#2076](https://github.com/gcs8/truenas-jbod-ui/issues/2076), [#2075](https://github.com/gcs8/truenas-jbod-ui/issues/2075)); UI health ignores a readable scheduled FULL failure status ([#1908](https://github.com/gcs8/truenas-jbod-ui/issues/1908)); `Backup status unavailable` does not yet name which status file is missing ([#2108](https://github.com/gcs8/truenas-jbod-ui/issues/2108)).
  - Scheduled full backups do not include SSH keys and TLS certificates ([#1966](https://github.com/gcs8/truenas-jbod-ui/issues/1966)).
  - Disk history stops following a disk when its pool or platform changes ([#2052](https://github.com/gcs8/truenas-jbod-ui/issues/2052)).
  - Saved bay assignments still override contradicting hardware readings instead of showing a dispute ([#1957](https://github.com/gcs8/truenas-jbod-ui/issues/1957)).
  - Storage Fabric page misses rename lockout, SMART timeout handling, and busy retry ([#1950](https://github.com/gcs8/truenas-jbod-ui/issues/1950)), and Connections omits a shelf reached by two HBAs on SCALE ([#1951](https://github.com/gcs8/truenas-jbod-ui/issues/1951)).

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | Draft prep only on `release/v0.24.9-prep` from `main` `bb88b70a1f858987e93699fde7589ba809754ced`. Version bump (`0.24.8` to `0.24.9`), changelog fragment collection, and final freeze PR have not run yet. | Blocked | |
| Python unit and syntax gates | yes | Pending final freeze commit CI run on Python 3.12 and 3.14, CodeQL, and Windows QA portable test run. | Blocked | |
| JavaScript syntax gates | yes | Pending final freeze commit CI run for JS syntax, npm lock, Node unit tests, and topology mutation suites. | Blocked | |
| Docker build and health gates | yes | Pending final freeze commit candidate image build on Linux QA, OCI revision verification, package minimums, and container/upgrade smokes. | Blocked | |
| Optional-sidecar runtime matrix | yes | Pending final freeze commit hosted fixture workflow and exact-image Linux QA eight-variant Compose matrix. | Blocked | |
| Full Playwright/browser gates | yes | Pending final freeze commit CI fixture/Admin browser specs and full UI coverage crawl beside v0.24.8 with independent tile review. | Blocked | |
| Feature-specific live API/UI gates | yes | Pending restored live-read-only Linux QA stack checks across configured systems and v0.24.9 user-facing behaviours. | Blocked | |
| Local release perf harnesses | yes | Pending final freeze commit candidate image app and History perf harness runs (three iterations each). | Blocked | |
| Linux QA restore gate | yes | Pending separate default `tar.zst` and explicit `7z` encrypted FULL restore receipts and live-read-only restore on Linux QA. | Blocked | |
| Restored Linux QA perf harnesses | yes | Pending restored Linux QA app and History perf harness runs after live History collection settles. | Blocked | |
| Snapshot/export/offline artifact gate | yes | Pending Auto and forced ZIP snapshot export estimate/download verification and offline Chromium smoke on restored Linux QA. | Blocked | |
| Docs/wiki/public-demo gate | yes | Pending final freeze commit demo rebuild, pinned Linux screenshot capture, pixel review (`PASS`), privacy scan, and `validate_release_wrap.py 0.24.9 --public-demo-only`. | Blocked | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki, public demo | Blocked | |
| GHCR publish verification | yes | Pending release tag `v0.24.9`, GitHub release publication, `Publish GHCR Image` run, and digest readback for `v0.24.9`, `0.24.9`, and `latest`. | Blocked | |
| Deployment refresh/sniff tests | yes | Pending QA canary update, pre-update encrypted FULL rollback backup, production update, health/count readback, and rollback receipt. | Blocked | |
| Post-release reopen | yes | Pending post-publish closeout PR updating first-install version pins (`v0.24.8` to `v0.24.9`), recording deployment evidence, and reopening development on `main`. | Blocked | |

## Version

v0.24.9 is planned as a patch release. No merged change carries `breaking`, the History SQLite schema version is unchanged from v0.24.8, and the design roadmap reserves `0.25` for the MCP server and the SSH key library. Note for owner confirmation before freeze: #1932 adds `UI_READ_ONLY` and `ADMIN_CONFIG_SOURCE` (both opt-in) and #2119 changes the Compose default of `ADMIN_AUTO_STOP_SECONDS` from `3600` to `0` (`feat` commits); confirm `0.24.9` rather than `0.25.0`.

## Planned deviations (same as v0.24.8)

- **No running Windows installation for fresh FULL exports:** the checklist asks for fresh exports from a running Windows Docker stack. As accepted for v0.24.8, Linux QA restores the retained complete FULL without network access and exports fresh `tar.zst` and `7z` archives through the candidate Admin API unless the owner asks for another source.
- **`dev_check.py --full` split:** POSIX source gates run as the exact-head CI jobs rather than one local command; Windows portable tests run as QA gate 5 on the Windows QA machine.
- **Merged PR list limit:** the checklist command `gh pr list --limit 1000` truncates the oldest merged PRs (over 1,050 merged PRs now); release tooling uses `--limit 3000`.
- **No large-database migration rehearsal:** the History database schema version is unchanged from v0.24.8.
- **No manual hardware writes during automated QA:** locate lights, certificate pinning, and account setup writes on real appliances are not exercised by read-only QA restores; any manual hardware verification must be recorded explicitly before claiming it.
