# Release Checklist

Use this checklist before cutting a tagged release.

The goal is to make releases boring, repeatable, and easy to audit later.

## Non-Negotiable Release Gate

- `docs/RELEASE_CHECKLIST.md` is the mandatory release gate for every tagged
  release. Version-specific QA docs can add release-specific checks, but they
  cannot replace or narrow this checklist.
- Every tagged release, including docs-only, patch, hotfix, runtime-only, and
  metadata releases, must have a release wrap with a completed checklist
  evidence table before the tag is pushed.
- Every applicable checklist item must be recorded as `Pass`, `Blocked`, or
  `N/A` in the release wrap. `N/A` requires a concrete reason. "Not enough
  time" is not a valid reason; stop the release instead.
  A narrow beta may also record four long gates as `Deferred`; see "Narrow
  beta" below. An rc or final release never may.
- Do not push the release tag until the pre-tag release wrap proves every
  pre-publish gate is `Pass` or justified `N/A`. Only inherently post-publish
  rows may remain `Blocked` at this point: `Docs/wiki/public-demo publication`,
  GHCR publish verification, deployment refresh/sniff tests, and post-release
  reopen. The separate `Docs/wiki/public-demo gate` covers the source review,
  diff, privacy, and checked-in artifact checks and must pass before tagging.
- Do not call the release complete until the final release wrap proves every
  required gate is `Pass` or justified `N/A`, including GHCR, deployment sniff
  tests, and the next development reopen.
- If a release is accidentally published without a complete checklist evidence
  table, do not delete, overwrite, or retag public artifacts unless the artifact
  is malicious or catastrophically unsafe. Prefer a SemVer patch correction
  release that documents the gap, remediation, and full gate evidence.
- If this checklist changes during release prep, rerun or re-evaluate the
  affected gates and update the release wrap before cutting the tag.
- Every stable release rebuilds the public demo from the release source. Ordinary
  pull requests do not, so the checked-in demo is normally older than `main`. Follow
  "Public demo rebuild" below before tagging. The pre-tag and final validators
  and the GHCR release workflow run
  `python scripts/validate_release_wrap.py <version> --public-demo-only` and
  refuse the release until the demo, screenshots, and pixel review match the
  release source and version.
- A prerelease (`vX.Y.Z-beta.N`, `-rc.N`) follows this whole checklist except
  the public demo rebuild and its screenshots, which wait for the next stable
  release. See "Prereleases" below.

## Required Release Wrap Evidence

Every `docs/RELEASE_WRAP_<version>.md` must include a checklist evidence table
using this shape:

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | command, commit, or URL | Pass/Blocked/N/A | reason |
| Python unit and syntax gates | yes | command output summary | Pass/Blocked/N/A | reason |
| JavaScript syntax gates | yes | command output summary | Pass/Blocked/N/A | reason |
| Docker build and health gates | yes | command output summary | Pass/Blocked/N/A | reason |
| Optional-sidecar runtime matrix | yes | command output summary | Pass/Blocked/N/A | reason |
| Full Playwright/browser gates | yes | command output summary | Pass/Blocked/N/A | reason |
| Feature-specific live API/UI gates | yes | API/browser evidence | Pass/Blocked/N/A | reason |
| Local release perf harnesses | yes | artifact path and summary | Pass/Blocked/N/A | reason |
| Linux QA restore gate | yes | separate default `tar.zst` and explicit `7z` receipts with observed format, export-source app version, candidate commit/image, counts, health, and smoke evidence | Pass/Blocked/N/A | reason |
| Restored Linux QA perf harnesses | yes | artifact path and summary | Pass/Blocked/N/A | reason |
| Snapshot/export/offline artifact gate | yes | command and browser smoke | Pass/Blocked/N/A | reason |
| Docs/wiki/public-demo gate | yes | changed files, reviewed source diff, privacy checks, checked-in artifact commands and results | Pass/Blocked/N/A | reason |
| Docs/wiki/public-demo publication | yes | exact wiki verification receipt, public-demo workflow run and Pages URL when applicable | Pass/Blocked/N/A | reason |
| GHCR publish verification | yes | workflow URL, full `name@sha256` image reference, and exact source revision | Pass/Blocked/N/A | reason |
| Deployment refresh/sniff tests | yes | validated private deployment receipt, exact Compose project/file/profile/service contract, pre-update rollback digest, running container image IDs, health/restart evidence, and rollback result | Pass/Blocked/N/A | reason |
| Post-release reopen | yes | branch, commit, version | Pass/Blocked/N/A | reason |

The wrap must also include the exact version, release commit, tag, GitHub
release URL when published, full `name@sha256` image reference and exact source
revision when published, pre-update rollback digest, running container image IDs,
validated private deployment-receipt result, exact Compose project/file/profile/service
contract, health and restart evidence, rollback result, public demo workflow or Pages URL
when applicable, the `Changelog coverage: pass (<N> PRs)` line from
`scripts/check_release_changelog_coverage.py`, the exact `Wiki drift
verification: PASS` receipt with its repository commit and external wiki
commit, and any known deviations from the checklist.

Before tagging, run the pre-tag release-wrap validator against the target
version. This binds the wiki source to the pre-tag `HEAD`:

```bash
version="<version>"
repo_commit="$(git rev-parse HEAD)"
wiki_commit="<full 40-character external wiki commit>"
python scripts/validate_release_wrap.py "$version" --phase pre-tag \
  --repository . \
  --repository-commit "$repo_commit" \
  --wiki-source https://github.com/gcs8/truenas-jbod-ui.wiki.git \
  --external-wiki-commit "$wiki_commit"
```

After GHCR publish, deployment sniff tests, and reopen work are recorded, run
the final release-wrap validator against the immutable release tag and the
external wiki commit recorded in the wrap (verified from the external wiki's
history so later install-page commits on the wiki do not break it):

```bash
version="<version>"
repo_commit="$(git rev-parse "v${version#v}^{commit}")"
wiki_commit="<full 40-character external wiki commit>"
python scripts/validate_release_wrap.py "$version" \
  --repository . \
  --repository-commit "$repo_commit" \
  --wiki-source https://github.com/gcs8/truenas-jbod-ui.wiki.git \
  --external-wiki-commit "$wiki_commit"
```

## Release Gate Order

1. Read this checklist, the active release issue/PR, and any maintainer-provided
   local handoff before doing release work.
2. Confirm scope, release branch, version, and whether the release is a normal
   feature release, patch, hotfix, docs-only correction, or process correction.
3. Draft or update the release notes and release wrap before tagging. Bump
   `app/__init__.py` to the release version. For a stable release, follow
   "Public demo rebuild" through the `--public-demo-only` check and leave
   the artifact PR open for the remaining pre-tag gates. A prerelease skips
   the rebuild (see "Prereleases").
4. Run local unit, syntax, hygiene, Docker health, optional-sidecar, browser,
   feature-specific, public-demo, perf, docs/wiki source-diff, and privacy gates.
5. Run the Linux QA Docker restore gate and restored-stack perf/browser gates.
6. Fill in the release wrap checklist evidence table and pass the pre-tag
   validator. The `Docs/wiki/public-demo gate` must be `Pass`; only its distinct
   publication row may remain `Blocked` with canonical owner-publication
   evidence.
7. Only after the pre-tag table is complete, merge/cut the release commit, tag
   it, push it, publish the GitHub release, and verify GHCR digest convergence.
8. Refresh and sniff-test local, Linux, and production deployments after GHCR
   is available.
9. The owner syncs the external wiki and public demo when those artifacts
   changed. Read back and verify the published bytes, then record workflow URLs
   and commit hashes.
10. Reopen the next development branch only after post-publish deployment
    evidence is recorded, then rerun the final release-wrap validator.

## Scope

- confirm the target version number
- confirm the release branch or snapshot branch is the intended source
- confirm no unrelated scratch files are staged

## Code And Runtime

- run the authoritative platform-aware full source gate from the repository
  root:
  - POSIX: `python scripts/dev_check.py --full`
  - Windows: `.\.venv\Scripts\python.exe scripts\dev_check.py --full`
  - on POSIX this runs full unittest discovery plus the shared source gates;
    record the final test count in the release wrap
  - on Windows this runs the centrally classified Windows portable suite and
    names every excluded suite/category/reason; record every named `SKIP` in the
    release wrap and use POSIX CI/Linux evidence for those contracts
  - the Windows result does not claim POSIX `fcntl`, ownership, permission,
    link, descriptor, or process-identity tests passed
- run targeted Python suites in addition to the wrapper when the release
  touches risky or recently changed surfaces:
  - Storage Fabric and platform data:
    `.\.venv\Scripts\python.exe -m unittest tests.test_sas_fabric tests.test_inventory tests.test_parsers tests.test_platform_parity_fixtures -v`
  - admin/setup/runtime control:
    `.\.venv\Scripts\python.exe -m unittest tests.test_admin_service tests.test_account_bootstrap tests.test_system_backup -v`
  - history/performance/export:
    `.\.venv\Scripts\python.exe -m unittest tests.test_history_service tests.test_perf tests.test_perf_harness tests.test_snapshot_export -v`
  - segmented history migration/query/backup:
    `.\.venv\Scripts\python.exe -m unittest tests.test_segment_migration tests.test_segment_sealer tests.test_segmented_history_reader tests.test_segmented_history tests.test_system_backup -v`
  - release/version behavior:
    `.\.venv\Scripts\python.exe -m unittest tests.test_release_status -v`
- use the wrapper's Python compileall result for changed Python plus shared
  app/test packages; raw reference:
  - `python -m compileall app admin_service history_service scripts tests`
- validate the target release wrap before tagging:
  - run the complete pre-tag command under `Required Release Wrap Evidence`
    above (use the final command there after post-publish evidence exists)
- use the wrapper's dynamic JavaScript syntax gates for app, admin, history,
  every `qa/*.spec.js`, and changed JS files; raw reference:
  - `node --check app/static/app.js`
  - `node --check app/static/sas_fabric_view.js`
  - `node --check admin_service/static/admin.js`
  - `node --check history_service/static/dashboard.js`
  - `for spec in qa/*.spec.js; do node --check "$spec"; done`
- run the browser smoke suites. Live-appliance specs require explicit opt-in;
  a bare `npx playwright test` is not a portable release command:
  - POSIX: `slot_focus_artifact="$(mktemp "${TMPDIR:-/tmp}/truenas-jbod-ui-slot-focus-XXXXXX.html")"`
  - POSIX: `trap 'rm -f -- "$slot_focus_artifact"' EXIT`
  - POSIX: `python scripts/build_current_source_browser_fixture.py --output "$slot_focus_artifact"`
  - POSIX: `PUBLIC_DEMO_ARTIFACT=public-demo/index.html SLOT_FOCUS_ARTIFACT="$slot_focus_artifact" npx playwright test qa/public-demo.spec.js`
  - POSIX: `rm -f -- "$slot_focus_artifact"`
  - POSIX: `trap - EXIT`
  - `npx playwright test qa/offline-snapshot.spec.js`
  - `PLAYWRIGHT_ADMIN_BASE_URL=http://127.0.0.1:8082 npx playwright test qa/admin-operations.spec.js`
  - `PLAYWRIGHT_LIVE_APPLIANCE_QA=1 npx playwright test qa/ui-switching.spec.js qa/esxi-smoke.spec.js`
    (only against an intentionally configured live stack)
- run hygiene checks before interpreting other diffs:
  - `git diff --check`
  - confirm this command emits no CRLF normalization warnings; `.gitattributes`
    keeps repo text files LF-normalized on Windows and Linux
- if the release includes recent Quantastor topology or cache work, sanity-check:
  - switch away from and back to the active Quantastor view
  - confirm mirrors do not briefly flatten into `disk > data`
  - confirm history does not log fake topology churn after middleware restarts or upgrades
- run the release performance harnesses against the local release-candidate
  stack and save the CSV-backed artifacts for comparison. If a harness is
  intentionally skipped, record the reason in the release wrap:
  - `python scripts/run_perf_harness.py --base-url http://127.0.0.1:8080 --iterations 3 --format markdown --label release-candidate`
  - `python scripts/run_history_perf_harness.py --base-url http://127.0.0.1:8081 --iterations 3 --format markdown --label release-candidate-history`
  - compare the generated `data/perf/latest.md`, `data/perf/history.csv`,
    `data/history-perf/latest.md`, and `data/history-perf/history.csv`
- rebuild the Docker image from the current branch tip:
  - `SOURCE_COMMIT="$(git rev-parse HEAD)" docker compose -f docker-compose.dev.yml up -d --build`
  - verify the exact image ID carries
    `org.opencontainers.image.revision=$(git rev-parse HEAD)` before using it in
    the private restore gate
- confirm the app is healthy:
  - `curl http://localhost:8080/livez`
  - `curl http://localhost:8080/healthz`
  - record the running version from `/livez` in the release wrap
- validate every optional-sidecar runtime mode from the same branch tip:
  - Run `scripts/run_compose_runtime_matrix.py` on the local Docker QA VM
    against the exact built image and base Compose file. It verifies the service
    set, health, auth boundary, exact OCI source revision, and authenticated alias
    and slot-mapping save/readback/restart/readback/clear cycles for every
    UI-bearing mode. UI variants use `tests/fixtures/compose-runtime-config.yaml`
    and a read-only synthetic WebSocket producer on the UI container's loopback.
    The producer is restarted with the UI and removed by the existing container
    teardown. An unread source must still refuse a mapping write without changing
    its revision or stored rows. The supplied `--config-fixture` remains the input
    for non-UI variants. The advisory [Release fixture QA workflow](../.github/workflows/release-fixtures.yml)
    runs the same eight variants on a disposable GitHub-hosted Ubuntu VM.
    It reuses the UI + history + admin variant for the restore drill's offline
    `qa/private-restore.spec.js` and `qa/admin-operations.spec.js` checks and one
    iteration of each perf harness. CI checks completion, not timing. No live
    specs, backup import, private data or hardware evidence belong in this job.
    A skipped job is not fixture evidence. Keep the exact release-image check,
    local and restored-stack timing comparisons, live appliance checks and the
    private restore drill as release gates. This synthetic gate does not use appliance or private data; a
    production-derived restore is a separate private QA gate
  - The separate production-derived restore gate is
    `scripts/run_private_qa_restore.py`. Its host requirements, approval token,
    egress boundary, and evidence expectations are documented in
    [`docs/PRIVATE_QA_RESTORE.md`](./PRIVATE_QA_RESTORE.md). Run it only on a
    disposable Docker host, never on hosted CI
  - Before the local matrix, require at least 3,072 MiB of available memory,
    5 GiB of free scratch space, no existing containers with the reserved JBOD
    UI names, and three unused loopback ports. Choose the ports from live state;
    for example,
    `--ui-port 19080 --history-port 19081 --admin-port 19082`
  - **UI only:** stop `enclosure-history` and `enclosure-admin`, keep
    `enclosure-ui` running, then confirm `:8080/livez`, `:8080/healthz`, and
    the browser smoke path still work without either sidecar
  - **UI + history:** run `enclosure-ui` plus `enclosure-history`, keep
    `enclosure-admin` stopped, then confirm `:8080/livez`, `:8081/livez`,
    `:8081/healthz`, `/api/history/status`, and history-enhanced UI paths
  - **UI + admin:** run `enclosure-ui` plus `enclosure-admin`, keep
    `enclosure-history` stopped, then confirm `:8080/livez`, `:8082/livez`,
    `:8082/healthz`, admin setup/maintenance surfaces, and runtime cards for
    the intentionally stopped history sidecar
  - **Admin only / initial setup:** start only `enclosure-admin`, confirm no UI
    or history service started, save a synthetic demo system/profile, read the
    files back, then start the UI from that saved configuration and verify it
    becomes healthy without rebuilding or weakening mount permissions
  - **UI + history + admin:** run all three HTTP services, then confirm UI,
    history, and admin health plus `Runtime Control` cards showing aligned
    running versions after startup or sidecar restarts
  - **Scheduler disabled:** start only `enclosure-backup-scheduler` through the
    `backup-scheduler` profile with both policy classes explicitly disabled;
    call `/internal/healthz` and `/internal/backups` through its Unix socket,
    confirm no artifact or running job, then remove the container and scratch
    state
  - **Scheduler enabled:** start `enclosure-admin` plus
    `enclosure-backup-scheduler` with only synthetic config backups enabled;
    call the scheduler through the Unix socket, request one config backup through
    the authenticated admin API, wait for verified/restorable local readback,
    verify it again, restart the scheduler, confirm the same artifact from the
    persisted catalogue, then remove all archive, catalogue, socket, container,
    network, and scratch state
- run the Linux QA Docker restore release gate before ship/no-ship:
  - for a segmented-history release, first complete an encrypted schema-v2
    export/mutation/import/query drill with historical data larger than the
    production history database. Verify hot-plus-segment counts, disk-followed
    history, scope history, catalog digests, and rollback preservation
  - run the scheduled FULL backup with `history_db`, verify its private durable
    status, and prove segmented hot retention stays blocked for missing, stale,
    failed, malformed, or history-excluding status before proving one recent
    successful status authorizes a bounded retention pass
  - prove broad queries fail when they exceed the 32-segment selection limit;
    never accept a plausible partial result
  - verify every history/admin/backup container mounts the whole history
    directory, not a file bind mount of `history.db`
  - stop the disposable development history stack after the drill and preserve
    only sanitized receipts
  - immediately before the one production deployment, take and verify a fresh
    encrypted FULL backup through Admin
  - create a disposable QA Docker stack on the Linux target using the current
    release-candidate source/image, a separate Compose project name, separate
    runtime directories, and a different port range such as
    `APP_BIND_ADDRESS=127.0.0.1`, `APP_PORT=18080`,
    `HISTORY_BIND_ADDRESS=127.0.0.1`, `HISTORY_PORT=18081`,
    `ADMIN_BIND_ADDRESS=127.0.0.1`, and `ADMIN_PORT=18082`
  - **Primary default-format round trip:** export an encrypted FULL backup from
    the long-running local Windows Docker admin API, not by copying host folders.
    Use the standard FULL configuration with no `7z` format override and the
    restore-controller path set: `config_file`, `runtime_overrides_file`,
    `profile_file`, `mapping_file`, `sas_fabric_alias_file`, `slot_detail_file`,
    `history_db`, `ssh_keys`, `tls_trust`, and `known_hosts` (the private
    controller rejects an archive missing any of them). Encrypted exports
    require a `passphrase`; read it from the private passphrase file and never
    record it in receipts or the release wrap
  - send
    `POST http://127.0.0.1:8082/api/admin/backup/export?stop_services=false&restart_services=true`
    with JSON body
    `{"encrypt":true,"passphrase":"<private passphrase, never recorded>","included_paths":["config_file","runtime_overrides_file","profile_file","mapping_file","sas_fabric_alias_file","slot_detail_file","history_db","ssh_keys","tls_trust","known_hosts"]}`;
    deliberately omit `packaging` so this gate follows the configured FULL
    default instead of forcing a format
  - copy that primary exported bundle to the Linux release target, inspect it,
    and require the observed `tar.zst` packaging before import; a `7z` result in
    the primary path is a release `HOLD`, not substitute coverage
  - import the primary archive, restart the disposable stack, and complete the
    aggregate and application readback below before starting compatibility work
  - **Legacy 7z readability round trip:** make a second encrypted FULL export
    from the same source API and path set, this time explicitly sending
    `{"encrypt":true,"passphrase":"<private passphrase, never recorded>","packaging":"7z","included_paths":["config_file","runtime_overrides_file","profile_file","mapping_file","sas_fabric_alias_file","slot_detail_file","history_db","ssh_keys","tls_trust","known_hosts"]}`
  - copy the legacy bundle separately, then perform a second complete export,
    inspect, import, restart, and readback round trip. Require the observed
    packaging to be `7z`; this backward-readability check cannot replace or be
    combined with the primary default-format result
  - keep a separate sanitized receipt for each round trip. Each receipt must
    retain `inspection.packaging` and `inspection.app_version` as the archive
    format and export-source application provenance, plus `source_commit` and
    `image_id` for the release candidate that performed inspection, import,
    restart, and readback. Record both receipt paths and results in the release
    wrap without copying raw private payloads
  - for each copied bundle, inspect it first through
    `POST http://127.0.0.1:18082/api/admin/backup/inspect`, confirm the required
    observed packaging and encryption mode plus aggregate counts, and retain its
    short-lived single-use inspection receipt only in memory
  - import that same backup through the disposable Linux admin API:
    `POST http://127.0.0.1:18082/api/admin/backup/import?stop_services=true&restart_services=true`
    with the same exported bundle as `application/octet-stream`, the observed
    mode in `X-Backup-Expected-Encryption`, and the receipt in
    `X-Backup-Inspection-Receipt`
  - confirm the restored Linux QA stack has the expected systems, profiles,
    storage views, runtime overrides, SAS Fabric aliases, slot-detail cache,
    history DB counts, and healthy UI/history/admin `/livez` and `/healthz`
  - if live validation requires local secret material such as SSH keys, TLS
    trust, or known-hosts files, restore it through an encrypted backup or copy
    it only into the isolated QA runtime directory. Do not bind-mount the
    long-running deployment's config directories into the disposable stack
  - run the browser smoke suite against the restored Linux QA stack, including
    admin smoke where available:
    `PLAYWRIGHT_BASE_URL=http://<linux-target>:18080`
    and `PLAYWRIGHT_ADMIN_BASE_URL=http://<linux-target>:18082`
  - after import, wait for any restored history/background collector pass to
    finish before running perf. Check `:18081/healthz` and do not start the
    main or history perf harness while `collection_running=true`
  - run both perf harnesses against the restored Linux QA stack and record
    Linux-specific labels in the local or target CSV trails:
    `release-candidate-linux-qa-restore` and
    `release-candidate-history-linux-qa-restore`
  - avoid running the main and history perf harnesses in parallel against the
    restored QA stack. The history sidecar may kick off forced inventory/SMART
    work after restore, and that can make the main harness time out on forced
    inventory. If this happens, wait for the collector to settle and rerun the
    affected harness; record the collision in the release wrap
  - when summarizing SAS Fabric diagnostics from API JSON, use the current
    `kernel_diagnostics` payload on controller objects, not an older
    `diagnostics` field name, so event-table evidence is not accidentally
    reported as missing
  - when a SAS Fabric SSH probe warning appears, capture the structured
    `raw.command_failures` rows for reason, exit code, context, context label,
    controller, and criticality instead of relying on the shortened UI warning
    text
  - run snapshot export estimate and download against the restored Linux QA UI,
    including at least one packaging change such as Auto to Force ZIP, and
    verify the exported offline artifact opens with `qa/offline-snapshot.spec.js`
    or an equivalent browser smoke
  - run feature-specific release checks that are not covered by the generic
    suites. For `0.20.0`, that includes restored `/api/sas-fabric`, dedicated
    `/sas-fabric`, Disk Path fault evidence, decoded event-table pagination,
    and SAS Fabric alias persistence
  - save Linux QA evidence under a versioned artifact folder and keep the
    disposable QA stack available until the post-publish deployment sniff test
    passes
  - do not keep raw admin import/export responses as evidence unless they are
    scrubbed. Import responses can echo configured systems and secret-bearing
    fields; keep summarized counts/status instead
  - recheck the long-running Windows and Linux stacks were not disturbed by the
    disposable restore work
- sanity-check the validated platform views in the live UI:
  - CORE
  - SCALE
  - GPU Server Linux
  - VMware ESXi
  - UniFi UNVR
  - UniFi UNVR Pro
  - Quantastor
- run feature-specific live API and browser checks for the release's main
  user-facing changes. The release-specific QA doc can define exact URLs and
  observations, but the release wrap must record the final evidence. For
  Storage Fabric releases, include at least:
  - CORE dedicated Storage Fabric Disk Path and Impact Map
  - SCALE/Linux SES-backed Disk Path
  - Quantastor read-only Storage Fabric path
  - ESXi read-only Storage Fabric path
  - unsupported or weak-evidence platform state copy
  - no browser console errors on release-facing paths
  - no nested scroll/overflow, column overlap, or first-click selection
    regression visible in screenshot-driven operator workflows
- if the release includes recent ESXi work, sanity-check:
  - the saved FatTwin ESXi system renders the `supermicro-fat-twin-front-6`
    view with the validated `02 05 / 01 04 / 00 03` numbering and a matched
    top-left test disk in slot `02`
  - direct StorCLI `State JBOD` members still render as `ESXi local JBOD`
    rather than a synthetic RAID class, and the topology reads enclosure-first
    (`ESXi local Enc > slot ... > direct disk`)
  - the ESXi detail pane stays read-only for RAID-management actions, but
    BMC-backed identify control is still available on the validated FatTwin
    path
  - the admin setup form recommends `root`, supports `Password Only / No Key`,
    keeps the Linux bootstrap / sudoers path disabled for the ESXi platform,
    and exposes the ESXi `Host Prep / Vendor Tool Upload` panel
  - if the docs still call out the older `AOC-SLG4-2H8M2` path, confirm that
    saved system still renders the board image and its two matched member slots

## Public demo rebuild

Required for every stable release; a prerelease skips it. Ordinary pull
requests leave the demo alone, so this is the only place it catches up with
the source.

1. Squash-merge the source-freeze PR into `main` first. Include the version
   bump and final demo inputs, but leave the demo and screenshots unchanged.
2. Set `freeze_pr` to the merged PR number. In a clean checkout, start the
   artifact-only PR from `origin/main`. Use the squash commit on `main` as
   the source revision, not the old release-branch head:

   ```bash
   set -euo pipefail
   git fetch origin main
   release_source_commit="$(gh pr view "$freeze_pr" --json mergeCommit --jq '.mergeCommit.oid')"
   git merge-base --is-ancestor "$release_source_commit" origin/main
   git switch -c "release/demo-${version}" origin/main
   python scripts/build_public_demo.py --output public-demo/index.html \
     --source-revision "$release_source_commit"
   python scripts/check_public_demo_artifact.py public-demo --require-current
   ```

   PR CI checks the recorded revision against the PR base. `--require-current`
   also checks that the declared inputs still match. If an input changed on
   `main` after the freeze, settle the release source on `main` before rebuilding.
3. Commit `public-demo/index.html` and push the artifact branch. Recapture the
   screenshots from that commit with the pinned Linux workflow in "Screenshots"
   below. Add the reviewed PNGs, manifest, and `docs/PUBLIC_SCREENSHOT_REVIEW.md`
   to the same PR; set `pixel_review` to `PASS` only after reviewing the bytes.
4. Run the release gate. It must print `Public demo is current for release`:

   ```bash
   python scripts/validate_release_wrap.py "$version" --public-demo-only
   ```

5. Once the pre-tag gates pass, squash-merge the artifact PR. Rerun the release
   gate on the resulting `main` commit before tagging it.

The same check runs in `.github/workflows/publish-ghcr.yml` when the GitHub
release is published, and fails before any image is pushed if a step was
missed. Publishing the rebuilt demo to Pages is still a separate
owner-approved `workflow_dispatch`.

## Screenshots

- follow [`SCREENSHOT_CAPTURE.md`](SCREENSHOT_CAPTURE.md); do not run the
  capture script on the release maintainer's workstation
- push the checked synthetic artifact, record its full commit SHA, and dispatch
  the pinned workflow from its default-branch definition:

  ```bash
  candidate_sha="$(git rev-parse HEAD)"
  gh workflow run capture-public-demo-screenshots.yml --ref main \
    -f ref="$candidate_sha" -f qualification_only=false
  ```

- identify that dispatch's run ID, require `gh run watch <run-id> --exit-status`
  to succeed, then retrieve its candidate artifact into a new empty directory:

  ```bash
  rm -rf /tmp/public-demo-screenshot-candidate
  gh run download <run-id> \
    --name public-demo-screenshot-candidate \
    --dir /tmp/public-demo-screenshot-candidate
  cd /tmp/public-demo-screenshot-candidate
  sha256sum --check sha256sums.txt
  ```

- review `capture.log` for the requested full commit SHA and pinned environment,
  `platform-fonts.json` for the rendered font families, and
  `proposed-manifest.json` for the same PNG hashes reported by
  `sha256sums.txt`; reject a missing or mismatched file
- do not capture a live app, admin page, operator config, local history, or
  private deployment for the public README or Wiki
- inspect the downloaded `public-demo-overview.png` and
  `public-demo-history.png` at the exact hashes in `sha256sums.txt`, then copy
  the reviewed bytes into both docs and Wiki locations
- after pixel review, set each manifest review field to `PASS` and run:
  - `python3 scripts/check_public_demo_artifact.py public-demo --require-current`
  - `python3 scripts/check_public_screenshots.py`
  - `python3 scripts/check_public_docs.py`
- require the docs and Wiki PNG copies to be byte-identical; remove obsolete
  images rather than keeping an unreferenced historical gallery

## Release Notes And Docs

- bump `app/__init__.py` to the release version
- build the bounded repository-wide merged pull request list. Do not date-filter
  it because a pull request can enter the candidate through an intermediate
  same-repository branch:
  `gh pr list -R gcs8/truenas-jbod-ui --state merged --limit 1000 --json number,mergedAt,labels,mergeCommit,baseRefName,headRefName,isCrossRepository > merged-prs.json`
- validate the fragments:
  `python scripts/changelog_fragments.py check`
- preview `## Unreleased` with the fragments merged in, each ending in the
  `(#N)` of its file name:
  `python scripts/changelog_fragments.py preview`
- run the coverage gate against the previous tag and `## Unreleased` (the
  existing bullets plus every fragment), then fix every missing pull request
  number before proceeding. It also fails, naming the file, when a fragment's
  number is not a pull request merged since the previous tag. For a
  squash-merged staging branch the outer pull request's fragment is the entry
  for the staged work; apply `no-changelog` to each inner pull request it
  reports as missing (the labels are read from `merged-prs.json`):
  `python scripts/check_release_changelog_coverage.py <previous tag> "## Unreleased" --merged-prs-json merged-prs.json`
- collect the fragments into the release section. This renames
  `## Unreleased` to `## vX.Y.Z - YYYY-MM-DD`, adds each fragment as a bullet
  ending in its `(#N)` under its subsection, after the bullets already there,
  and deletes the fragments it consumed (it prints them):
  `python scripts/changelog_fragments.py collect --version X.Y.Z --date YYYY-MM-DD`
  It refuses, writing nothing, when a fragment changed between the read and
  the write. After the write it deletes a fragment only while its bytes are
  still the ones it read; a fragment that changed, or that it cannot delete,
  is left in place and listed, the other fragments are still deleted, and the
  run exits non-zero. A second run for the same version is refused and lists
  the fragments still present. Either compare them with the written section,
  delete the ones already in it and commit, or restore `CHANGELOG.md` and
  `changelog.d/` together, `git restore CHANGELOG.md changelog.d`, and collect
  again; restoring `CHANGELOG.md` alone loses the fragments that were already
  deleted. It keeps the text of the
  older sections and writes LF line endings, which `.gitattributes` requires.
  Review the diff; only `changelog.d/README.md` may remain, and the release
  wrap validator refuses a release tree with any other fragment. The release
  pull request deletes fragments that are already on `main`, so the
  maintainer applies `changelog-edit-ok` to it after reading its diff; the
  coverage run on the new section below is what catches a lost number
- write three to five `### Highlights` bullets, review every
  `### Upgrade notes` bullet as an operator would, and rerun the coverage gate
  against the final header
- render and retain the release body head:
  `python scripts/render_release_notes.py "## vX.Y.Z - YYYY-MM-DD" > release-notes.md`
- record the exact `Changelog coverage: pass (<N> PRs)` line in the release wrap
- refresh the checked-in release notes file for the target tag, for example
  `docs/RELEASE_NOTES_<version>.md`
- review `README.md` for stale version or milestone wording
- review `docs/ROADMAP.md` for stale "current direction" text
- review profile/config docs for dead or outdated comments, especially builder
  mode and custom-profile authoring guidance
- review the repo `wiki/` pages for stale setup or release wording
- freeze the repository commit that supplies `wiki/`, then verify the published
  wiki HEAD against that exact commit. Use the owner-confirmed full external
  commit ID:

  ```bash
  repo_commit="$(git rev-parse HEAD)"
  wiki_commit="<full 40-character external wiki commit>"
  python scripts/verify_wiki_drift.py \
    --repository . \
    --repository-commit "$repo_commit" \
    --wiki-source https://github.com/gcs8/truenas-jbod-ui.wiki.git \
    --external-wiki-commit "$wiki_commit"
  ```

  The command must print these four lines with concrete values:

  ```text
  Wiki drift verification: PASS
  Repository commit: <sha>
  External wiki commit: <sha>
  Compared files: <count>
  ```

  Copy the four values into the `Docs/wiki/public-demo publication` evidence
  cell on one line, separated by semicolons. A missing, extra, or changed page
  or image keeps that row `Blocked`. The verifier does not publish anything.
- for every release after v0.22.2, run the complete final release-wrap
  validator command under `Required Release Wrap Evidence`. It resolves the
  repository commit from the immutable version tag and checks the recorded
  external wiki commit in the external wiki's history (requiring it to be
  reachable from external wiki `HEAD`), rejecting a supplied commit that does
  not match that tag or the wrap receipt. Once the first-install wiki pages
  advance for the new release, verify the newer external wiki `HEAD` against
  `main` with `scripts/verify_wiki_drift.py`. Write its `main` commit, wiki
  commit and result into the `Post-release reopen` row. Leave the receipt of
  the tag as it is

  During the pre-tag phase, the `Docs/wiki/public-demo gate` must record `Pass`
  evidence for every applicable source review, source diff, privacy scan, and
  checked-in artifact check. Publication is recorded separately. The
  `Docs/wiki/public-demo publication` row may remain `Blocked` only with the
  machine-readable evidence form
  `Pending owner publication: external wiki`,
  `Pending owner publication: public demo`, or
  `Pending owner publication: external wiki, public demo`. A blocker for GHCR,
  deployment, reopen work, or any other gate does not satisfy this row. A
  publication `Pass` always requires the live comparison and exact receipt.
- add the completed checklist evidence table to the release wrap before the
  tag is cut
- if the release changes public-demo behavior or data, review the synthetic
  fixture at `tests/fixtures/public_demo/public_demo.json` in the source-freeze
  PR. After the "Public demo rebuild" and screenshot review, verify the
  artifact PR from a clean checkout without overwriting the reviewed bytes:
  - on POSIX, use failure-safe temporary-file and environment cleanup:

    ```bash
    slot_focus_artifact="$(mktemp "${TMPDIR:-/tmp}/truenas-jbod-ui-slot-focus-XXXXXX.html")"
    cleanup_public_demo_check() {
      rm -f -- "$slot_focus_artifact"
      unset PUBLIC_DEMO_ARTIFACT SLOT_FOCUS_ARTIFACT
    }
    trap cleanup_public_demo_check EXIT
    python -m unittest tests.test_public_demo_fixture tests.test_public_demo_deterministic -v
    python scripts/build_public_demo.py --output public-demo/index.html --check
    python scripts/check_public_demo_artifact.py public-demo --require-current
    python scripts/check_public_docs.py
    python scripts/check_public_screenshots.py
    python scripts/build_current_source_browser_fixture.py --output "$slot_focus_artifact"
    PUBLIC_DEMO_ARTIFACT=public-demo/index.html SLOT_FOCUS_ARTIFACT="$slot_focus_artifact" npx playwright test qa/public-demo.spec.js
    cleanup_public_demo_check
    trap - EXIT
    ```
  - on PowerShell, preserve the same failure-safe boundary:

    ```powershell
    try {
        & .\.venv\Scripts\python.exe -m unittest tests.test_public_demo_fixture tests.test_public_demo_deterministic -v
        & .\.venv\Scripts\python.exe scripts/build_public_demo.py --output public-demo\index.html --check
        & .\.venv\Scripts\python.exe scripts/check_public_demo_artifact.py public-demo --require-current
        & .\.venv\Scripts\python.exe scripts/check_public_docs.py
        & .\.venv\Scripts\python.exe scripts/check_public_screenshots.py
        $slot_focus_artifact = [System.IO.Path]::GetTempFileName()
        try {
            & .\.venv\Scripts\python.exe scripts/build_current_source_browser_fixture.py --output $slot_focus_artifact
            $env:PUBLIC_DEMO_ARTIFACT = "public-demo/index.html"; $env:SLOT_FOCUS_ARTIFACT = $slot_focus_artifact; npx playwright test qa/public-demo.spec.js
        } finally {
            Remove-Item -LiteralPath $slot_focus_artifact -ErrorAction SilentlyContinue
        }
    } finally {
        Remove-Item Env:PUBLIC_DEMO_ARTIFACT -ErrorAction SilentlyContinue
        Remove-Item Env:SLOT_FOCUS_ARTIFACT -ErrorAction SilentlyContinue
    }
    ```
  - record fixture provenance, fixture and artifact hashes, declared-input
    mutation results, privacy scan, and browser result in
    `Docs/wiki/public-demo gate` before tagging
  - keep exact fixture-byte approval and Pages publication separate; pushes to
    `main` only verify the checked-in directory
  - publish only through a separately approved `workflow_dispatch` run, then
    record that workflow plus public readback in
    `Docs/wiki/public-demo publication`
  - test the known-good republish source before a rollback. This does not publish
    or change the current worktree:

    ```bash
    known_good_commit="<full reviewed commit>"
    rollback_root="$(mktemp -d "${TMPDIR:-/tmp}/truenas-jbod-ui-pages-rollback-XXXXXX")"
    cleanup_rollback_check() {
      git worktree remove --force "$rollback_root/repo" 2>/dev/null || true
      rm -rf -- "$rollback_root"
    }
    trap cleanup_rollback_check EXIT
    git worktree add --detach "$rollback_root/repo" "$known_good_commit"
    (
      cd "$rollback_root/repo"
      python3 scripts/check_public_demo_artifact.py public-demo
    )
    cleanup_rollback_check
    trap - EXIT
    ```
  - if rollback is needed, revert through a pull request, merge only after fresh
    exact-head checks, run the manual Pages workflow at the new `main`, and
    require its byte-readback and browser jobs to pass

## Config And Examples

- review `.env.example` if any defaults changed
- review `config/config.example.yaml`
- review `config/profiles.example.yaml`
- confirm no dead config keys or misleading comments remain

## Git Hygiene

- inspect `git status`
- inspect the final commit set with `git log --oneline`
- make a final release-prep commit if needed
- preferred repo flow is:
  - do release work on a `release/vX.Y.Z` or `hotfix/vX.Y.Z-*` branch
  - push the branch and open a PR into `main` so all blocking checks run
  - merge only when every required check passes
  - tag the merged `main` commit, not the side branch tip
- create the annotated release tag after merge
- before tagging, re-open the release wrap and verify every checklist evidence
  row is complete

## Publish

- confirm the release wrap checklist evidence table is complete before any
  publish action
- push `main`
- push the release tag
- if `wiki/` changed, the owner reviews the exact page and image diff and
  publishes it to the GitHub wiki. No release command may push the wiki
  automatically
- read back the public wiki HEAD with `scripts/verify_wiki_drift.py`; require a
  byte-for-byte pass and put its exact repository commit, external wiki commit,
  and file count in the `Docs/wiki/public-demo publication` row
- create the GitHub release from generated categories plus the reviewed
  changelog head: `gh release create <tag> --generate-notes --notes-file release-notes.md`
- publish the GitHub release page so the `Publish GHCR Image` workflow runs
- wait for the `Publish GHCR Image` Actions run to finish successfully
- confirm GHCR has the expected release tags:
  - `ghcr.io/gcs8/truenas-jbod-ui:vX.Y.Z`
  - `ghcr.io/gcs8/truenas-jbod-ui:X.Y.Z`
  - `ghcr.io/gcs8/truenas-jbod-ui:latest` for a stable release, or `:dev` for a
    prerelease
- for a stable release, the change that records `GHCR publish verification` as
  `Pass` in `docs/RELEASE_WRAP_<version>.md` must also update the five
  first-install files to the new release tag (`README.md`,
  `wiki/Quick-Start.md`, `wiki/Docker-and-GHCR-Deployment.md`, `wiki/Home.md`,
  and `scripts/build_setup_builder.py`), or `scripts/check_public_docs.py` will
  fail CI; keep the pre-tag wrap row `Blocked` until the image is published
- a manual `Publish GHCR Image` run publishes branch, sha or custom tags from
  any ref for QA; it refuses `latest` unless it runs from `main` or a stable
  release tag, `dev` unless it runs from `main` or a complete `vX.Y.Z` release
  tag with an optional prerelease/build suffix, and a version tag unless it runs
  from the matching git tag. Commas and whitespace separate manual image tags;
  shell syntax and filename patterns in the input are never expanded
- after the new image is available, update the real long-running deployments
  cleanly and record a final sniff test for each one:
  - local Windows Docker stack
  - Linux Docker stack
  - production deployment
  - confirm the expected tag/digest/version, service health, and the primary UI
    smoke path on each instance
- use `gh` or the GitHub UI for GitHub-side actions such as PRs, issues, and
  release-page preparation

## Prereleases

A version with a SemVer prerelease suffix, such as `v0.24.0-beta.1`, is a
prerelease. Anything that is not a full release ships this way.

- Publish the GitHub release with **Set as a pre-release** checked. The
  `Publish GHCR Image` workflow refuses a release whose tag suffix and
  prerelease flag disagree.
- GHCR receives `vX.Y.Z-beta.N`, `X.Y.Z-beta.N` and `dev`. It never moves
  `latest`, which stays on the newest stable release.
- Skip "Public demo rebuild" and "Screenshots". The docs, wiki and privacy
  checks in the `Docs/wiki/public-demo gate` row still need `Pass`; its
  evidence says `public demo deferred: prerelease`.
  `validate_release_wrap.py` does not require a current demo for a prerelease.
- Every other gate in this checklist still applies.
- The in-app update check reads GitHub's latest stable release, so a beta
  never prompts a stable install to upgrade.

## Narrow beta

The maintainer's narrow-beta policy lets a small beta defer the longest gates
to the next full run. A deferred gate is not a pass and not a waiver.

- Eligibility: every path changed since the previous release tag is under
  `app/static/`, `app/templates/`, `tests/`, `qa/`, `docs/` or `wiki/`, is a
  `*.md` file (including `CHANGELOG.md`), or is release/QA-only tooling the
  image never copies. The explicit reviewed list is
  `NARROW_BETA_QA_TOOLING` in `scripts/validate_release_wrap.py`; it includes
  the wrap, changelog-coverage, docs, wiki and artifact checkers, source-check
  and test-shard runners, release/perf/restore harnesses, and browser fixture
  builders and crawler. A contract test parses Dockerfile `COPY`/`ADD` sources
  and rejects any listed tool or a directory containing one. This is not a
  blanket exception for `scripts/`: the four history scripts copied into the
  image remain runtime code and disqualify a narrow beta. The
  release version bump in `app/__init__.py`, `package.json` and
  `package-lock.json` is allowed only when complete old/new blobs differ at
  the expected version assignments and nowhere else, byte for byte. Missing
  assignments, renamed/deleted files and non-version edits disqualify it.
  Any other path (`app/*.py`, `app/services/`, `history_service/`,
  `admin_service/`, `Dockerfile`, Compose files, requirements, other scripts,
  migrations, workflows) makes the beta full.
- Only a beta (`vX.Y.Z-beta.N`) can be narrow. An rc and a final release are
  always full and must `Pass` every gate.
- Still required: exact-head CI and Codex review, `dev_check.py --full`, the
  image build, browser specs for the touched areas, the human-view gate, and the
  deploy and examination rows.
- May be `Deferred`: `Optional-sidecar runtime matrix`, `Local release perf
  harnesses`, `Linux QA restore gate` (legacy live restore, `tar.zst` and `7z`
  round trips) and `Restored Linux QA perf harnesses`.
- `Feature-specific live API/UI gates` and `Full Playwright/browser gates`
  remain required mixed rows, not deferrable rows. Both must record `Pass`
  for their required narrow parts: touched-area API/UI checks, fixture browser
  specs and human-view checks. Their evidence must name the long subchecks
  separately: `CORE VM checks and Archive comparator: Deferred to the next
  rc/final full run`; `Full UI crawl: Deferred to the next rc/final full run`.
  Do not mark either entire row `Deferred`. Snapshot/export/offline artifact
  qualification also remains required or needs a concrete `N/A` reason.
- Wrap wording, near the top:

  ```text
  Release mode: narrow beta
  Previous release tag: `vX.Y.Z-beta.N`
  ```

  Each deferred row has Result `Deferred` and evidence that says
  `Deferred to the next rc/final full run`.
- `validate_release_wrap.py` checks all of this. It runs `git diff
  --name-only --no-renames` from the declared tag to the candidate (`HEAD`
  before tagging, the release tag after), requires the declared tag to be the
  latest earlier release tag and an ancestor of the candidate, and lists every
  disqualifying path. Every eligibility Git call disables replacement objects
  with `GIT_NO_REPLACE_OBJECTS=1`. A missing tag or failed git command fails
  the check, as does a `Deferred` row without narrow mode, on any other gate,
  or on an rc or final version.
- The next rc or final release runs every deferred gate and records it as
  `Pass`.

## After Release

- confirm the pushed tag matches the intended commit
- confirm the GitHub README renders the new screenshots correctly
- confirm the wiki publish completed if applicable and rerun the final
  release-wrap validator with the exact wiki verification arguments
- next-cycle source work may begin before production deployment only in a
  separate clean worktree after the tag and immutable image are published. Keep
  the production release lane frozen, and do not mark `Post-release reopen` as
  `Pass` until deployment evidence and the final release-wrap validator pass.
- after local, Linux, and production deployments are all current and healthy,
  tear down only the temporary Linux QA restore containers, networks, and
  scratch runtime directories
- follow-up work adds fragments under `changelog.d/`; do not reopen an
  `Unreleased` section in `CHANGELOG.md` (the next `collect` creates the
  release section from the fragments)
- `git mv` the previous release's `docs/RELEASE_NOTES_<version>.md` and
  `docs/RELEASE_WRAP_<version>.md` into `docs/archive/` so only the current
  release stays at the top level; `scripts/validate_release_wrap.py` reads
  archived wraps from there
- update `HANDOFF.md` and `TODO.md` with the shipped release state, GHCR digest,
  external wiki/public-demo state, deployment sniff results, and next branch
  only after the post-publish gates above are recorded
