# Release wrap: v0.24.9

Prepared: December 26, 2026

Release mode: full
Previous release tag: `v0.24.8`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

Published on December 26, 2026, at 6:23 PM ET: [release](https://github.com/gcs8/truenas-jbod-ui/releases/tag/v0.24.9), tag `v0.24.9` on `b1a1846a5c372bee4165935cf442a031712be3a5`.

**Owner decision,** December 26, 2026: publish. The production installation followed the same evening, after a separate decision.

Source freeze: `f6a98ba77184da806f291d7a0122a61ca87dba7f` on `main`. [#2127](https://github.com/gcs8/truenas-jbod-ui/pull/2127) set the version and collected the changelog. Two changes followed it: [#2132](https://github.com/gcs8/truenas-jbod-ui/pull/2132) (the History store loads on Windows again, found by the Windows gate) and [#2133](https://github.com/gcs8/truenas-jbod-ui/pull/2133) (Dark Reader). All gates below ran on that final commit. Its tree equals the reviewed head of #2133. The artifact PR after it changes only the changelog, docs, wiki, pictures and the demo, all outside the Docker build context. The image ID below belongs to a local QA build and is not a registry digest. Coverage and the strict pre-tag check passed again on the merged artifact commit, [#2137](https://github.com/gcs8/truenas-jbod-ui/pull/2137), before tagging.

Changelog coverage: pass (32 PRs)

36 PRs have merged since tag `v0.24.8`: 32 with changelog entries and four labelled `no-changelog` (#2111, #2118, #2127, #2132).

## Scope (34 changes)

All 34 non-closeout changes on `main` since `v0.24.8` (plus #2111, `no-changelog`, which recorded v0.24.8 publication and production update):

- **Security:** #2110 (reliable `Remove disk serial numbers` scrubbing in debug bundles).
- **Features and settings:** #1932 (`UI_READ_ONLY` display mode, `ADMIN_CONFIG_SOURCE=managed`, plain refused-save and proxy errors), #2119 (Admin keeps running by default with `ADMIN_AUTO_STOP_SECONDS=0`, turning certificate pinning off, unsaved-system SSH trust isolation, container-name restore checks, `confirm_unpaused=true`), #2117 (consistent `.env` parsing across services, shared API error shape `ok`/`detail`/`request_id`, `.env.example` cache defaults, backup job `PATH_*` Compose forwarding, `ADMIN_PUBLIC_ORIGIN` link), #2116 (`APP_SSH_CONNECT_WAIT_SECONDS`, safe shared-host SSH reads, clearer SMART and SCALE setup errors, loopback-only Python tests and privacy check).
- **Fixes found by trying all changes together:** #2128 (a full backup made with a lost History no longer counts for retention, a running History shows the loss at once, refusals keep the restore receipt), #2129 (one rule for disk health words, unknown bays in Topology, request slots, hidden BMC views), #2131 (restore onto a file or folder mounted on its own is refused before anything changes; no note is left when the settings folder is read-only).
- **Backups and restore:** #2101 (interrupted-restore notices, History lock-out until repaired, abandoned work-folder cleanup), #2088 (lost-History detection, backup protection, **Start over** flow), #2114 (lost remote target cleanup continuation, unmounted `filesystem` target guard, NFS/ZFS download workspaces, empty files in encrypted `7z`, bounded backup metadata), #2122 (UI `/healthz` `Backup status unavailable` and `truenas_jbod_ui_backup_status_available` metric).
- **History and SMART health:** #2086 (count SMART `FAILED!` and SAS failure predictions as failed disks, `no clear result` label), #2069 (remember failed disks across unread bays and History restarts, `Failed disks` line on History page), #2083 (segmented History newest-row ordering and slow/busy multi-enclosure exports), #2120 (due-reading cadence, 30 s startup lock wait, SQLite <3.43 FULL backups, restart-resilient segmented cleanup deadline, Admin History degraded detail), #2125 (3 s write-lock wait for health checks during collection).
- **Platforms, inventory, and Storage Fabric:** #2079 (TrueNAS busy-slot leak fix and shared concurrent refreshes), #2126 (TrueNAS CORE background SMART waits for running inventory read, no immediate retry of timed-out detail calls), #2089 (QuantaStor partial API handling, unread HA node warnings, owning-node SMART for saved views), #2030 (Proxmox parallel node reads and offline node skipping), #2085 (BMC unread bays as `Unknown`, BMC disk totals, Supermicro BMC web sign-out), #2115 (ESXi BMC bay placement, manual-bay RAID SMART, `esxi-packages` host prep isolation/timeouts, missing StorCLI reporting), #2094 (saved-view isolation, no cached busy SMART answers, no green "No disks" on unreadable hosts), #2090 (Storage Fabric PHY counters, CORE kernel event severity, disk-scoped Fault Evidence, kernel HBA target numbers, second BMC controller), #2091 (Topology fault/path/expander checks, `STORAGE DATA LOADED` chip and red critical count).
- **Admin, setup, scripts, and QA/CI:** #2081 (Admin per-system drive/shelf/layout/secret isolation and System ID copy), #2084 (**Check setup** preflight checks, partial setup rollback on Linux/QuantaStor, SCALE 23.10 keyless account setup), #2080 (`update_immutable_deployment.py` rollback recovery and `prepare_nonroot_bind_mounts.py` `0640` SSH modes and interrupt rollback), #2112 (screen-reader labels and CI browser leg speedup), #2113 (read-only live UI crawler and route-class validation), #2118 (`no-changelog`: Windows portable test list check, PR type labels, coverage floor).
- **After the freeze PR:** #2132 (History store loads on Windows, CI check hides what Windows lacks, `no-changelog`), #2133 (Dark Reader no longer recolours the dark pages; browser-drawn parts of the main page are dark).

## Open points

- **Nothing was tried by hand on real hardware.** Nobody pressed a locate light, pinned a certificate, pulled a failed disk or ran an account check on a real system. The restored stack only read. It read TrueNAS CORE, TrueNAS SCALE, one Linux server, UniFi UNVR and UNVR Pro, QuantaStor through its API, and one ESXi host without StorCLI. It did not read ESXi with StorCLI, any BMC or Proxmox.
- **Lost History and interrupted restores** were played in real containers with made-up data, not with real data: update from v0.24.8 and back, 23 kills during a restore with the config folder mounted, a single mounted `config.yaml`, and a settings folder that Admin can only read. A power cut and network shares were not tried.
- **QuantaStor can show `QuantaStor API: partial` after the update.** On the QA system `haGroupEnum` is refused. v0.24.8 only wrote that to its log. The bays are complete and History goes on, as the wiki says.
- **ESXi without StorCLI now counts 0 disks** instead of 2. v0.24.8 counted bays it had not read. Both bays stay visible as unknown.
- **The time of a full History pass swings a lot** with these systems: 207 s and 295 s in two runs of v0.24.9, 270 s in v0.24.8, with a limit of 300 s. Compare it after the update.
- **The restored stack left four places out of History,** exactly as v0.24.8 did: both bay groups of the ESXi host (no StorCLI), UNVR and UNVR Pro. The production installation records both UNVRs.
- **#2132 widened a test tool, not a product promise:** TNJ runs in Linux containers. The Windows run covers the portable tests only.
- **User-facing open issues on GitHub** (verified not closed by the changes above):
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
| Scope and branch | yes | [Freeze #2127](https://github.com/gcs8/truenas-jbod-ui/pull/2127) set the application and three npm version fields to 0.24.9 and collected all changelog fragments. The entry of #2133, which came later, was collected with this page. Only `changelog.d/README.md` is left. Coverage as above. See [release notes](RELEASE_NOTES_0.24.9.md). | Pass | |
| Python unit and syntax gates | yes | On the final commit, [CI Preflight](https://github.com/gcs8/truenas-jbod-ui/actions/runs/51930729804) ran 8,327 tests on Python 3.12 and again on 3.14, OK with two skips each, with compileall, Ruff and diff hygiene. [CodeQL](https://github.com/gcs8/truenas-jbod-ui/actions/runs/51930729813) passed. Windows QA ran all 72 portable modules: 1,563 tests, OK, 35 skipped. `dev_check.py --full` was not run as one command; its source gates ran as these CI jobs. | Pass | |
| JavaScript syntax gates | yes | The same CI run passed syntax and npm lock. Node ran 2,793 tests: 2,785 passed, 0 failed, 8 skipped. All five topology mutation jobs passed. | Pass | |
| Docker build and health gates | yes | Linux QA built `sha256:14804d075554c59320aef89c60ce39bff36d4f6f9376938cd401410dbc5424e4` from the final commit with that full OCI revision. It runs as 10001:10001, answered `/livez` (0.24.9) and `/healthz` with HTTP 200 and `ok` without a network, and met all eight package minimums. The exact-image Compose smoke passed, and so did both CI upgrade smokes and the container smoke. | Pass | |
| Optional-sidecar runtime matrix | yes | On that image and in the [hosted fixture run](https://github.com/gcs8/truenas-jbod-ui/actions/runs/51928545021) on the identical tree: eight variants, five alias and five mapping cycles, one Admin setup, one disabled scheduler check, one backup cycle and two journal reads. Removal was verified. | Pass | |
| Full Playwright/browser gates | yes | CI passed 711 fixture specs and 19 Admin specs. The offline browser specs passed in every restore, the live read-only specs in the live one. A crawl of the synthetic fixtures captured 552 pictures per version (138 states of 15 targets, 390 to 3840 pixels wide) and reported no unexplained error, v0.24.8 reported six. The pictures of both versions were compared pixel by pixel, and every kind of difference has a named cause. It ran in batches on a shared remote browser, because longer sessions were cut off. | Pass | |
| Feature-specific live API/UI gates | yes | The restored live-read-only stack answered HTTP 200 for inventory, enclosures, storage views and Storage Fabric of eight systems, one of them a demo layout without a connection, and for the History and Admin health and status reads. Differences from v0.24.8 are the two under Open points. SSH of UNVR, UNVR Pro, QuantaStor and ESXi is marked as failed, as with v0.24.8: at least one command failed, not the connection. All 11 shelves print the numbers of their layout. No light notice appeared without pressing a light. Inventory used gzip and answered 304 on a conditional read. | Pass | |
| Local release perf harnesses | yes | On the QA image with an invented source: nine app and four History workflows, three iterations each. The hosted fixture run passed both as well. | Pass | |
| Linux QA restore gate | yes | Two separate restores without outside network, each from a fresh encrypted FULL exported by the candidate: default `tar.zst` and explicit `7z`, both from version 0.24.9 with all ten groups, eight systems, 141,461 events and 5,169,755 readings, equal to the source. Both passed inspection, import, count reconciliation, restart, edit cleanup, health and browser checks. A live-read-only restore of an older `7z` from 0.22.2 passed the same and a full History pass. See [Restores and deviations](#restores-and-deviations). | Pass | |
| Restored Linux QA perf harnesses | yes | After the live History pass, nine app and four History workflows, three iterations each. See [Timing](#timing-against-v0248). | Pass | |
| Snapshot/export/offline artifact gate | yes | On the restored live-read-only stack, Auto and forced ZIP estimates matched the downloaded bytes and both size headers. Both exports opened offline in Chromium without an outside request or a page error. | Pass | |
| Docs/wiki/public-demo gate | yes | Reviewed the changes since v0.24.8 to the wiki, the changelog and the release notes. Demo rebuilt from the final commit, [pixel review](PUBLIC_SCREENSHOT_REVIEW.md) passed, `validate_release_wrap.py 0.24.9 --public-demo-only` passed. | Pass | |
| Docs/wiki/public-demo publication | yes | Wiki drift verification: PASS; Repository commit: b1a1846a5c372bee4165935cf442a031712be3a5; External wiki commit: e5a71260b81a30f2df64c6fe43712afcf79ea4be; Compared files: 28. The [manual publication run](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52025253332) succeeded on the tagged commit. The [live demo](https://gcs8.github.io/truenas-jbod-ui/) has the same bytes as the tagged file. | Pass | |
| GHCR publish verification | yes | [Publish GHCR Image](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52024398427) succeeded on the tagged commit. `v0.24.9`, `0.24.9` and `latest` resolve to `ghcr.io/gcs8/truenas-jbod-ui@sha256:465db21a1b142fa3bebcaf8aac31b091859e6b5d27477a2bfef00d356107b4e3`. Its `linux/amd64` image has OCI revision `b1a1846a5c372bee4165935cf442a031712be3a5` and version `0.24.9`. | Pass | |
| Deployment refresh/sniff tests | yes | The QA installation ran the published image first. Production was updated on December 26, 2026, at 7:25 PM ET with one restart of 29 s, after a verified and protected FULL. Bays and outside access matched the state before. The first two hourly History passes took 123 s and 143 s. v0.24.10 replaced it on December 27. See [Production update](#production-update). | Pass | |
| Post-release reopen | yes | Development continued on `main` after `v0.24.9` and led to v0.24.10. The application version stayed `0.24.9` until its freeze. | Pass | |

## Version

v0.24.9 is a patch release. No change carries `breaking`, the History database schema is unchanged, and there are no new endpoints that need a setting and no down-migrations. The two new settings of #1932 are off by default. #2119 changes a default in the Compose files, which the upgrade notes put near the top. The design documents reserve 0.25 for the MCP server and the SSH key library.

## Timing against v0.24.8

Average of three, on the same restored data with real systems. These systems also served the production installation at the same time.

| Measurement | v0.24.8 | v0.24.9 |
| --- | ---: | ---: |
| Full History pass over all systems (one pass) | 270 s | 207 s |
| Forced refresh of a TrueNAS CORE system | 24.3 s | 25.6 s |
| Inventory from the cache | 17 ms | 10 ms |
| Storage views from the cache | 136 ms | 126 ms |
| Main health | 15 ms | 17 ms |
| Export estimate, whole workflow | 175 ms | 298 ms |
| History health | 7 ms | 11 ms |
| History page | 18 ms | 21 ms |

The slow values swing between runs. In the first round, on `16626706`, the pass took 295 s and the forced refresh 40.8 s. So these numbers show neither a gain nor a loss there.

## Restores and deviations

- The checklist asks for exports from a running Windows installation. There is none. The candidate restored the complete retained FULL (0.24.0-rc.5) without a network and exported it twice through its own Admin. The two required restores used these files. Ryoko (maintainer agent) accepted this, as for v0.24.8.
- The first round of the gates ran on `16626706`. The Linux gates passed there, the Windows gate failed (#2132). Its results are not used here.
- The QA scripts are those of v0.24.8 with new version, commit and image constants. The workaround for empty files in `7z` exports (#2103) is gone, because #2114 fixed it.
- The older archive has no runtime overrides or SAS Fabric aliases. Existing host keys were used and no new one was learned.
- No migration rehearsal with a database larger than production ran. The schema is unchanged.
- All temporary containers, networks, volumes, images and exports are gone. Containers, networks, volumes and folders on the QA host match the list from before the round.
- The checklist's `gh pr list --limit 1000` no longer returns every merged pull request. A limit of 3,000 was used.

## Production update

December 26, 2026, 7:25 PM ET, from v0.24.8 to v0.24.9.

Evidence the checklist asks for. The private receipts were checked by Ryoko (maintainer agent) and stay private.

| Item | Value |
| --- | --- |
| Deployment contract | Kubernetes, not Compose: one StatefulSet with one pod, containers `ui`, `history`, `admin` and `backup-scheduler`, image pinned by digest, changed through a reviewed GitOps pull request, sync without pruning |
| Image in all four containers | `sha256:465db21a1b142fa3bebcaf8aac31b091859e6b5d27477a2bfef00d356107b4e3`, read back from the running pod, 0 restarts, all ready |
| Digest before the update, for going back | `sha256:217b5b8368b230535b08a90620f135d7e49ae3c9afbc98939f59fea9ed799bc0` |
| Backup receipt | Encrypted FULL in two places, 228,852,837 bytes, same SHA-256, both verified and protected |
| Rollback | Not needed and not carried out. Way back: revert the GitOps change and recreate the pod |
