# Release wrap: v0.24.11

Prepared: December 28, 2026

Release mode: full
Previous release tag: `v0.24.10`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

Source freeze: `972695b99bddb19ad36386646f98b75c89a7ed3a` on `main`, [#2184](https://github.com/gcs8/truenas-jbod-ui/pull/2184). Its tree equals the reviewed head `f2a1f1d09548898f55ff1aab21210738c70e79d1`. All gates below ran on that commit unless a row says otherwise. The artifact PR after it changes only docs, wiki, pictures and the demo, all outside the Docker build context. The image ID below belongs to a local QA build and is not a registry digest.

This is the second freeze. The first, [#2176](https://github.com/gcs8/truenas-jbod-ui/pull/2176), failed the read-only test on a real TrueNAS CORE system: History missed the temperatures and hourly values of its NVMe disks. [#2182](https://github.com/gcs8/truenas-jbod-ui/pull/2182) fixed that, and the test was repeated.

Published on December 28, 2026, at 10:05 AM ET: [release](https://github.com/gcs8/truenas-jbod-ui/releases/tag/v0.24.11), tag `v0.24.11` on `5238a4c5dc525e8594e329aa67bb7a36cef68578`.

**Owner decision,** December 28, 2026: publish, and then update the production installation. Both are done.

Changelog coverage: pass (10 PRs)

## Scope

Since `v0.24.10` (`6b10d9701ae60e99438532b67d96a72890118e6b`), 14 pull requests reached `main`. Ten supplied entries for `## v0.24.11 - 2026-12-28`. The other four are `no-changelog`: #2163 and #2164 recorded v0.24.10 publication and deployment, #2176 and #2184 are the two freezes.

- #2161 and #2162: bay colours follow reported health and dated SMART results on the main page, saved views, Storage Fabric and offline copies. An occupied bay with no health report still counts.
- #2167 and #2168: a failed read no longer erases the last SMART result. CORE reads NVMe health through the API. The page shows the reason for a failed read and updates in place. Locate lights need not wait for a saved view's SMART reads.
- #2182: the slow self-test list of TrueNAS no longer belongs to ordinary reads, History keeps CORE temperatures when SMART fails, and every shelf of a system stays current.
- #2174: new BMC-only systems can use fixed bay numbers. Existing systems keep their numbering and warn when disks can shift on the drawing.
- #2169: new encrypted Full backup schedules in Admin include keys and trust files. Existing schedules require an explicit choice to include them.
- #2170: the scheduler checks the destination folder again for each operation and refuses a second spelling of the same folder.
- #2171 and #2159: Admin names unusable address settings and lets you correct them. Long addresses wrap in notices and red buttons stay red on the main page.

## Open points

- **Real systems were only read.** A restored installation read TrueNAS CORE and SCALE, one Linux server, two UniFi recorders, QuantaStor and one ESXi host. Nobody pressed a locate light, pulled a disk or changed a setting on a real system. No BMC, no Proxmox and no ESXi with StorCLI was read.
- **Simulated or test folders only:** fixed bay numbers on BMC-only systems, a changed or remounted backup folder, keys in scheduled backups, Admin addresses.
- **As in v0.24.10,** the two recorders refuse SSH in the QA installation and the ESXi host has no StorCLI. Six occupied bays of the recorders are therefore still marked absent in that restored History. Ryoko (maintainer agent) accepted this again.
- **The self-test list of TrueNAS** still blocks other requests for about 24 seconds on the tested CORE system, but only about four times a day. Rare cases during that time: [#2183](https://github.com/gcs8/truenas-jbod-ui/issues/2183).
- **The QA stack is gone.** The checklist keeps it until the check after the publication. It was removed before the tag, as for v0.24.10. Ryoko (maintainer agent) accepted this: a test installation in Kubernetes checks the published image instead.
- See [release notes](RELEASE_NOTES_0.24.11.md) for the rollback steps and known limits (#2172, #2173, #2175).
- The final wiki check can fail after the first-install pages advance past the tagged version (#2166). Verify both versions separately and keep the final gate open until resolved.

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | [#2176](https://github.com/gcs8/truenas-jbod-ui/pull/2176) set the application and three npm version fields to 0.24.11, [#2184](https://github.com/gcs8/truenas-jbod-ui/pull/2184) collected the last changelog fragments. Only `changelog.d/README.md` is left. Coverage as above. See [release notes](RELEASE_NOTES_0.24.11.md). | Pass | |
| Python unit and syntax gates | yes | On the freeze commit, [CI Preflight](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52246277251) ran 8,444 tests on Python 3.12 and again on 3.14, OK with two skips each, with compileall, Ruff and diff hygiene. [CodeQL](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52246277178) passed. Windows QA ran all 73 portable modules: 1,582 tests, OK, 37 skipped. `dev_check.py --full` was not run as one command; its source gates ran as these CI jobs. | Pass | |
| JavaScript syntax gates | yes | The same CI run passed syntax and npm lock. Node ran 2,844 tests: 2,836 passed, 0 failed, 8 skipped. In that run all five topology mutation jobs reported that no topology code or test changed since #2182. All five ran and passed in [CI Preflight for #2182](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52243097055) (`ec62d34b3e2c5cf478d6bc624f512d01ee6e2525`), whose program and test code is the same. | Pass | |
| Docker build and health gates | yes | Linux QA built `sha256:61d325e7e67577416fd0eb430d8dd8fc07d104060b4bf2871bb26d4f9fe22a52` from the freeze commit with that full OCI revision. It runs as 10001:10001, answered `/livez` and `/healthz` with HTTP 200 and `ok` without a network, and met all eight package minimums. The exact-image Compose smoke passed, and so did both CI upgrade smokes and the container smoke. The update from the published v0.24.10 image and both ways back in the release notes worked with made-up data. | Pass | |
| Optional-sidecar runtime matrix | yes | On that image: eight variants, five alias and five mapping cycles, one Admin setup, both scheduler states and two journal reads. Removal was verified. The [hosted fixture run](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52241165168) passed on the last commit of #2182, whose program code is the same. | Pass | |
| Full Playwright/browser gates | yes | CI passed 711 fixture specs and 20 Admin specs. One browser job first hit its time limit on a slow runner with no failed test, and passed when it ran again. The offline browser specs passed in every restore, the live read-only specs in the live one. A crawl of the synthetic fixtures captured 552 pictures (138 states of 15 targets, 390 to 3840 pixels wide) of v0.24.10 and of the first freeze, and again of the second. It reported no fault. v0.24.10 had 23 pages that were too wide in a narrow window. Another model explained every larger difference from v0.24.10. Between the two freezes 515 pictures are identical; representative cases from the other 37 (including the largest heat map difference, search, the Admin differences and the one difference in height) were captured again and were then equal. | Pass | |
| Feature-specific live API/UI gates | yes | On the restored live-read-only stack, each of the four NVMe disks of the CORE system got 13 of 13 temperatures in one hour, each from its own inventory reading, and power-on hours, bytes read and bytes written in both hourly passes. The disks of its two shelves got 689 of 689 temperatures. The self-test list was read outside the passes, and no inventory read asked for it. No refresh of a shelf was dropped in favour of another shelf. In round one only two bays of one Linux server changed colour, from green to blue on the first view, and turned green with their SMART result. The redacted exports of the real shelf contained no known identifier; the unredacted control did. | Pass | |
| Local release perf harnesses | yes | On the freeze image with an invented source: nine app and four History workflows, three iterations each. None was more than 25 % and more than 50 ms slower than with v0.24.10. The hosted fixture run passed both as well. | Pass | |
| Linux QA restore gate | yes | Two separate restores without outside network, each from a fresh encrypted FULL exported by the candidate: default `tar.zst` and explicit `7z`, both with all ten groups and with counts equal to the source. Both passed restart, edit cleanup, health and browser checks. A live-read-only restore of an older `7z` from 0.22.2 passed the same and two full History passes. In round one, scheduled FULLs with and without made-up keys restored into empty installations, and a wrong passphrase was refused; that code did not change afterwards. | Pass | |
| Restored Linux QA perf harnesses | yes | After the live History pass, nine app and four History workflows, three iterations each. See [Timing](#timing-against-v02410). | Pass | |
| Snapshot/export/offline artifact gate | yes | On the restored live-read-only stack, Auto and forced ZIP estimates matched the downloaded bytes and both size headers. Both exports opened offline in Chromium without an outside request or a page error. | Pass | |
| Docs/wiki/public-demo gate | yes | Reviewed the changes since v0.24.10 to the wiki, the changelog and the release notes; another model checked the statements against the code. Demo rebuilt from the freeze commit, [pixel review](PUBLIC_SCREENSHOT_REVIEW.md) passed, `validate_release_wrap.py 0.24.11 --public-demo-only` passed. | Pass | |
| Docs/wiki/public-demo publication | yes | Wiki drift verification: PASS; Repository commit: 5238a4c5dc525e8594e329aa67bb7a36cef68578; External wiki commit: aa60a928ac73d5fb1359760b525fff74575d1793; Compared files: 28. The [manual publication run](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52322343811) succeeded on the tagged commit and checked that the [live demo](https://gcs8.github.io/truenas-jbod-ui/) has the same bytes as the tagged file. | Pass | |
| GHCR publish verification | yes | [Publish GHCR Image](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52321930493) succeeded on the tagged commit. `v0.24.11`, `0.24.11` and `latest` resolve to `ghcr.io/gcs8/truenas-jbod-ui@sha256:d0f402af559469f06236dbd463b443db099a2b550ed1cd12fcbc9b5fddcf7d55`. Its `linux/amd64` image has OCI revision `5238a4c5dc525e8594e329aa67bb7a36cef68578` and version `0.24.11`. | Pass | |
| Deployment refresh/sniff tests | yes | The QA installation ran the published image first, for eight minutes without a restart or warning. Then production was updated with one restart of about 34 seconds. All containers run the published digest and none has restarted. Bays, outside access and Admin match the state before. The previous digest and a checked, protected FULL are kept as the way back. See [Production update](#production-update). | Pass | |
| Post-release reopen | yes | Development continues on `main` after `v0.24.11` on `5238a4c5dc525e8594e329aa67bb7a36cef68578`. The application version remains `0.24.11` until the next release. Follow-ups that need release notes use `changelog.d/` fragments, not a new `Unreleased` section. | Pass | |

## Version

v0.24.11 is a patch release. The History database schema is unchanged. The older scheduler rejects `backups.full.include_keys`. The older app ignores `first_bmc_bay_number`. Do not rely on the drawing after switching versions without restoring the old settings.

## Timing against v0.24.10

On the same restored data with real systems. These systems also served the production installation at the same time.

| Measurement | v0.24.10 | First freeze | v0.24.11 |
| --- | ---: | ---: | ---: |
| Full History pass over all systems | 249 s | 182 s | 98 s and 98 s |
| Forced refresh of a TrueNAS CORE system, average of three | 26.2 s | 32.9 s | 1.5 s |

The difference comes from the self-test list, which each read of the CORE system used to wait for.

## Production update

On December 28, 2026, at 10:34 AM ET, from v0.24.10 to v0.24.11, with one restart. Checked against readings from just before:

- **Way back:** a fresh encrypted FULL, verified and protected in two places, and the digest of v0.24.10.
- **Bays:** the same slot counts on all eight systems (default enclosure, storage views and 375 tracked slots in History). A reading 80 minutes after the update showed no bay in fault state.
- **Full History passes:** 73 s with every readable system, and before that 47 s without the QuantaStor, which had refused a request. No collection error. With v0.24.10: 98 s and 145 s.
- **NVMe disks of the CORE system:** every one has power-on hours, bytes read and bytes written from both hourly passes, and a temperature from each of the 15 passes after the first. The first pass right after the start had none. This is what the first freeze failed.
- **Systems with several shelves:** no refresh was dropped in the first 75 minutes. v0.24.10 had counted about 250 in one day.
- **QuantaStor:** four of the reads in the first 75 minutes failed because of one refused disk request; the next read was complete again. v0.24.10 also had 27 failed background reads of this system in one day; its counter doesn't name the error. [#2188](https://github.com/gcs8/truenas-jbod-ui/issues/2188)
- **As before the update:** no StorCLI on the ESXi host, QuantaStor doesn't know one group query, and some SSH commands fail on UNVR and UNVR Pro.

Evidence the checklist asks for. The private receipts were checked by Ryoko (maintainer agent) and stay private.

| Item | Value |
| --- | --- |
| Deployment contract | Kubernetes, not Compose: one StatefulSet with one pod, containers `ui`, `history`, `admin` and `backup-scheduler`, image pinned by digest, changed through a reviewed GitOps pull request, sync without pruning |
| Image in all four containers | `sha256:d0f402af559469f06236dbd463b443db099a2b550ed1cd12fcbc9b5fddcf7d55`, read back from the running pod, 0 restarts, all ready |
| Digest before the update, for going back | `sha256:e3becfc7f1b87b8803a0264260a2ac70af06f01a260ada08dd96343a015845be` |
| Backup receipt | Encrypted FULL in two places, 231,324,172 bytes, same SHA-256, both verified and protected |
| Rollback | Not needed and not carried out. Way back: revert the GitOps change and recreate the pod. Restore the FULL if the data has to go back too |
