# Release wrap: v0.24.6

Prepared: December 15, 2026

Release mode: full
Previous release tag: `v0.24.5`

Checklist: [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md)

**Do not tag.** The private Linux restores, restored browser, performance and export checks, and live platform checks need owner approval and evidence. The disposable fixtures below do not clear those gates.

Source freeze: [#1877](https://github.com/gcs8/truenas-jbod-ui/pull/1877) at `f21e32f381fc2fdf04a83c0667abc479ef44aaab` on `main`. The artifact branch changes only the public demo, screenshots, manifest and review, `wiki/Home.md` and this wrap. None is a Docker build input. The candidate image ID below identifies a local build, not a published registry digest.

Changelog coverage: pass (5 PRs)

The v0.24.6 section names #1858, #1859, #1860, #1873 and #1877. The previous release record (#1854) and the inner PR collected through #1860 (#1875) carry `no-changelog`.

## Scope

This stable patch changes QuantaStor multipath SMART reads, disk identity checks and leftover sudo grant handling (#1860). Admin can check service health without Docker controls (#1858) and list platform-provided SSH keys (#1859). The UI accepts readable, read-only SSH pins under strict checking (#1873). See the [release notes](RELEASE_NOTES_0.24.6.md) for the upgrade steps and identity changes.

The disposable Admin validation used `main` at `8a88d6d4a91dad3466d7d4f0b9e3efbd435a583c`, which still reported 0.24.5. The diff to the freeze contains only release documentation, changelog collection and version assignments. These results cover unchanged behavior, not a new VM run of the versioned image:

- Through Admin, CORE, SCALE and Ubuntu refused missing or incorrect host pins, accepted verified pins and passed recheck. Ubuntu also exercised host-key replacement and restoration, administrative-account refusal, exact rules with sudo 1.9.9, and removal of eligible wildcard and slot-specific grants while retaining a deny rule. Repeated CORE and SCALE setup preserved unrelated keys and collapsed duplicates. The VM fixtures were restored and checked.
- The browser selected a read-only platform key, completed setup and saved the runtime path. **Password only** saved an empty key path. This did not test password authentication. Separate local fixtures exercised Docker History stop/start, three service cards without lifecycle buttons under a simulated Kubernetes environment, and strict versus non-strict health with a read-only pins file. These were not a Kubernetes rollout or live inventory checks.
- No encrypted QuantaStor multipath device was available. Synthetic path-selection and policy tests do not prove physical SMART access or History continuity.

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | #1877 set `app/__init__.py`, `package.json` and both root lockfile versions to 0.24.6, collected seven fragments and added the release notes. Only `changelog.d/README.md` remains. `check_release_changelog_coverage.py v0.24.5 "## v0.24.6 - 2026-12-15"` passed with the merged PR list and observed wiki tip. Four Highlights and the Upgrade notes rendered. The tip check does not establish wiki equality. | Pass | |
| Python unit and syntax gates | yes | [CI Preflight](https://github.com/gcs8/truenas-jbod-ui/actions/runs/49651953848) on `f21e32f3` passed both Python compile and unittest jobs and all eight shards. [CodeQL](https://github.com/gcs8/truenas-jbod-ui/actions/runs/49651954230) passed. The local Admin, bootstrap, backup, runtime, health, SMART, inventory and release selection ran 1,328 tests, OK. Config and profile checks ran 52 tests, OK. Linux full gate and Windows portable results below. | Pass | |
| JavaScript syntax gates | yes | CI passed syntax and npm lock checks on `f21e32f3`. Local syntax checks passed. The full run counted 2,708 tests: 2,700 passed, 8 skipped (generated demo and package installation), 0 failed. | Pass | |
| Docker build and health gates | yes | CI passed container smoke and both upgrade smoke jobs. Local image `sha256:b9a1d8e12c2ebc1f2eb448960abcc14126053164b0f87187d3adafb4dac9e8f1` and the Compose build both carried the full freeze OCI revision. The image ran as 10001:10001. Each network-disabled smoke returned 200 from `/livez` (0.24.6) and `/healthz` (ok). The isolated daemon lacked a default bridge, so the Compose retry used a build-only network override. All six installed packages met their floors: `openssl`, `libssl3t64`, `openssl-provider-legacy` at `3.5.10-1~deb13u1`, `libzstd1` at `1.5.7+dfsg-1+deb13u1`, `libc6` and `libc-bin` at `2.41-12+deb13u6`. | Pass | |
| Optional-sidecar runtime matrix | yes | [Hosted fixture QA](https://github.com/gcs8/truenas-jbod-ui/actions/runs/49653405151) passed on `f21e32f3`. On a separate disposable daemon in isolated network and mount namespaces, `run_compose_runtime_matrix.py --release-fixture-checks` on the local image ID passed all eight variants, five alias and five mapping cycles, one Admin setup, one disabled scheduler and one backup cycle, and two journal reads. Offline browser and both fixture performance checks passed. The runtime directory, containers, custom networks and volumes were verified absent. | Pass | |
| Full Playwright/browser gates | yes | CI passed all four fixture legs and Admin clean-room QA. Local Chromium passed 34 offline snapshot tests on the freeze and 12 public-demo tests on `fe554907`. Pending owner-approved browser runs on both restored formats and the live-read-only restore, including the release UI review. | Blocked | |
| Feature-specific live API/UI gates | yes | In the network-disabled image, eight invalid Admin requests across trust, preflight, bootstrap, setup, QuantaStor nodes and ESXi install returned 422 with only `type`, `loc` and `msg` in each error. The synthetic marker was absent from responses and container logs. See Admin validation above. Pending owner-approved CORE, SCALE, Linux, ESXi and QuantaStor inventory, enclosure, storage-view, fabric, History and Admin checks, including gzip and conditional reads. Physical encrypted multipath SMART remains unverified. | Blocked | |
| Local release perf harnesses | yes | On the candidate image with a synthetic inventory source, `run_perf_harness.py` (`release-candidate`, nine workflows) then `run_history_perf_harness.py` (`release-candidate-history`, four) completed three iterations each. The collector finished before timing with zero consecutive background failures. Both health checks were OK. Private `perf/` and `history-perf/` CSV, JSON and Markdown results agree at `f21e32f3`. The stack was removed. | Pass | |
| Linux QA restore gate | yes | Pending owner-approved disposable Linux restores. Record separate encrypted FULL default `tar.zst` and explicit `7z` receipts with observed format, source version, schema, candidate identity, counts, restart survival, health and browser evidence. Also run the legacy live-read-only restore. The retired standby is not a restore target. | Blocked | |
| Restored Linux QA perf harnesses | yes | Pending the restored collector pass. Run the application and History harnesses serially, three iterations each, with `release-candidate-linux-qa-restore` and `release-candidate-history-linux-qa-restore` labels. | Blocked | |
| Snapshot/export/offline artifact gate | yes | On synthetic data the redacted Auto and forced ZIP estimates matched downloaded bytes and both size headers. Both offline pages opened in Chromium with no HTTP requests or page errors. The fixture inventory also returned gzip with a weak ETag and 304 on conditional read. Repeat on the owner-approved restored Linux stack. | Blocked | |
| Docs/wiki/public-demo gate | yes | Source diff and synthetic fixture reviewed below. `check_public_docs.py` passed. Public privacy, docs contract and changelog tests ran 114 tests, OK with two skips (no Unreleased section and a Compose-only recipe, separately exercised on the freeze). The demo rebuilt from the freeze, all declared-input mutations were rejected, the screenshot pairs matched and all 12 public-demo browser tests passed. The v0.24.5 rollback source also passed the artifact checker. | Pass | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki, public demo | Blocked | |
| GHCR publish verification | yes | Pending the GitHub release, publish workflow, digest and OCI revision readback for both version tags and `latest`. | Blocked | |
| Deployment refresh/sniff tests | yes | Pending owner approvals for the Kubernetes canary and production separately. Verify the immutable image, service health, versions, restart counts and UI/API reads. Before production, verify a fresh encrypted FULL backup and preserve the previous digest for rollback. | Blocked | |
| Post-release reopen | yes | Pending publication, deployment receipts and final validation. Resume on `main` with fragments, not an Unreleased section. | Blocked | |

### Platform results

On clean `f21e32f3`, `python scripts/dev_check.py --full` returned `FINAL: PASS` on Linux with CPython 3.14.5, locked runtime dependencies and a short private temporary directory. Python ran 7,789 tests, OK with nine skips: six Compose checks, one infrastructure-values check, one `promtool` check and one check for an Unreleased section. The six Compose tests passed separately with Compose installed. Compileall, Ruff, JavaScript, diff hygiene, the performance baseline and prior demo integrity passed. Local Prometheus rule validation skipped because `promtool` was absent. The first CI shard for each Python version ran the rule check successfully.

The Windows portable selection from `scripts/dev_check.py` on the freeze ran 1,520 tests across 67 modules under CPython 3.12.14, OK with 30 skips. The skipped tests were in `test_history_released_schema_upgrades` (7), `test_public_docs_contract` (5), `test_tls_trust` (5), `test_system_setup_api_dialect` (3), `test_ipmi_duplicate_bays` (2), `test_startup_config` (2) and one each in `test_changelog_fragments`, `test_ci_browser_legs`, `test_logging_config`, `test_prometheus_alert_rules`, `test_unittest_identities` and `test_unittest_shards`. This was the portable Python selection, not POSIX coverage. It excludes the `fcntl` history/backup import graph, POSIX filesystem and identity semantics, Windows event-loop timing, Bash syntax tooling, topology mutation runner self-tests and Linux singleton runner trial.

### Source and artifact checks

The review against v0.24.5 covered the changelog, release notes, roadmap, SSH setup, example settings and profiles, and the wiki pages for Admin, Docker deployment, Home, operations, SSH, troubleshooting and upgrades. The README and synthetic fixture did not change. Wiki drift against the observed external tip `120f4bcac4f3aa3b635a4250411dcffe05e256d7` on `fe554907` found those seven changed pages and the two PNGs among 28 files. Publication is separate.

- `tests/fixtures/public_demo/public_demo.json` SHA-256: `32016864b4a744c6513cad413b67e196b51ca9954c947cd7a531457a9a92ac2b`. Of the 47 declared inputs, `app/__init__.py`, `app/config.py` and `app/models/domain.py` changed since the prior demo. Outside the parity manifest, only version and build identity changed in the HTML.
- `public-demo/index.html` from `f21e32f3` SHA-256: `25d89a086de0903d220577b942acd8a2759ee12c481b82a84e2549ce2201fb0b`. The [pinned workflow](https://github.com/gcs8/truenas-jbod-ui/actions/runs/49653398044) captured `0a0bccf0d1e57c5bbcefc1dc14c8279249e3fd6a` twice. The PNG pairs were identical. The [pixel review](PUBLIC_SCREENSHOT_REVIEW.md) covers both exact images and the copies in `wiki/images/`.
- On `fe554907`, 63 demo fixture and deterministic tests ran, OK, including rejection of every declared-input mutation. `build_public_demo.py --check`, `check_public_demo_artifact.py public-demo --require-current`, `check_public_screenshots.py` and `validate_release_wrap.py 0.24.6 --public-demo-only` passed. `qa/public-demo.spec.js` passed with the tracked HTML and a separate current-source slot-focus fixture.

### Known issues and rollout checks

- #1679: The StorCLI work meter can count extra trace lines on CPython 3.12.3. Both tests passed on CPython 3.12.16 in the candidate image. #1876: A long temporary path can exceed the History fixture's Unix socket limit. Use a short private temporary directory.
- #1878: An empty `ADMIN_CLEAN_BACKUP_TARGETS_JSON` list can select all managed containers, including Admin, for maintenance. Do not use an empty list to mean no services. Review the effective targets before any maintenance that stops services.
- #1879: The key-path refusal message uses old labels. The current controls are **Type a path**, **Use an existing key** and **Password only (no key)**.
- After an approved QuantaStor update, review **Check setup** and rerun **Set up the user** on each node with permission to change its grants. Verify the encrypted device, multipath identity, physical path, SMART counters and History continuity. Neither deployment nor host changes are authorized by this record.