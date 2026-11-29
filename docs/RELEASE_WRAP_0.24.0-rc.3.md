# Release wrap: v0.24.0-rc.3

Date: `2026-11-27`

Release mode: full
Previous release tag: `v0.24.0-rc.2`

## Scope

Release branch: `release/v0.24.0-rc.3`.
Base: `main` at `f7c1f77f8f9abbe97b156e757c987b8dee0b2cb4`.
The tag, registry publication and deployment are outside phase A. No
qualification result is carried forward from rc.2. The release follows
`docs/RELEASE_CHECKLIST.md`, including its prerelease rules.

Release cut: `8354ca490259909aa2297f922a40d0ef2f69edcb`.
Qualification outcome: **Pass** for phase A, subject to exact-head CI on this
wrap and the release PR review gate. No registry image or deployment was made.
Local QA image `sha256:ec5bb8770cae50a8b4557d1277d10204b218b6afc6e84f711479d743ad709eb0` is pinned to the cut.

Changelog coverage: pass (24 PRs)

## Checklist evidence

| Gate | Required | Evidence | Result | N/A Reason |
| --- | --- | --- | --- | --- |
| Scope and branch | yes | Additive release cut; source and built-image manifests confirm that only the five approved UI assets/templates changed from the preceding rc.3 cut. Native changelog coverage is 23 required PRs; #1507 is also documented. Actual prerelease resolver emits only the fixed rc.3 version aliases and dev. | Pass | |
| Python unit and syntax gates | yes | Clean exact-cut dev_check --full: 7,280 run, 7 skipped, no failures; compile and source gates passed. Exact-cut CI passed all eight Python shards and both aggregates. | Pass | |
| JavaScript syntax gates | yes | Exact-cut maintained syntax and unit gates passed; 2,577 passed, 5 skipped, zero failures. | Pass | |
| Docker build and health gates | yes | Exact-cut image build and OCI revision/version verified. Disposable health checks and restart evidence passed. Test installation restored to original IDs and digest, healthy with zero restarts; task resources absent. Not deployment acceptance. | Pass | |
| Optional-sidecar runtime matrix | yes | Fresh exact-cut 8/8 Compose variants passed, including root-template and persistence coverage. | Pass | |
| Full Playwright/browser gates | yes | Fresh 16 fixture/Admin/demo specs on the cut: 607 passed, no skips or failures. Read-only crawl: 42/42; 40 targets, 1,021 states, 1,664 native captures across 390/1600/1920/3840; zero unknown errors, blocked requests or writes. Human-view inspected live topology at 1600/3840 with pins, inspectors and export dialog, plus prior exact-cut synthetic retry/cancel cases. | Pass | |
| Feature-specific live API/UI gates | yes | CORE 11/11 and membership comparator 53/53 carried from the earlier rc.3 cut with proven unchanged backend/controller inputs and verified immutable receipts. Four fresh feature controllers and fresh immediate census passed. Current pre/post-hold segment paths, metadata and file bytes match. Read-only appliance observation closed without new alert-check mail or retained-session increase. | Pass | |
| Local release perf harnesses | yes | Fresh exact-cut app/history stock pairs passed; three iterations each, native CSV/JSON and mapping readback. | Pass | |
| Linux QA restore gate | yes | Fresh FULL encrypted tar.zst and explicit 7z exports and both offline round trips passed. Fresh legacy live restore passed count and restart readback, offline and live browser, app/history perf and final cleanup. Later disposable-stack setup instantiates the same data for the crawl, not a repeat qualification claim. | Pass | |
| Restored Linux QA perf harnesses | yes | Fresh exact-cut app/history stock pairs passed; three iterations each, native CSV/JSON and mapping readback. Readiness timeout 330 seconds. | Pass | |
| Snapshot/export/offline artifact gate | yes | Fresh source and restored HTML/ZIP snapshot exports and native offline rendering passed. Private artifacts not published. Browser estimate latency is tracked separately in #1558. | Pass | |
| Docs/wiki/public-demo gate | yes | Release metadata, notes, docs/privacy checks and checked-in public demo evidence passed. Public demo deferred: prerelease. Exact external wiki publication is a separate owner gate. Wrap-only head requires its own CI. | Pass | |
| Docs/wiki/public-demo publication | yes | Pending owner publication: external wiki | Blocked | |
| GHCR publish verification | yes | The fixed version aliases, dev and both revision aliases matched the manifest digest below. The stable alias did not move. | Pass | |
| Deployment refresh/sniff tests | yes | Both QA installations adopted the published digest after verified backups. The twin retained 59/59 disks, matched 157 API responses and passed the delayed Archive observations. Alex's VM retained 11/11 disks and passed 30 API reads and guarded browser smoke. Both installations were healthy on independent readback. | Pass | |
| Post-release reopen | yes | Final release validation must precede reopen. | Blocked | |

## Crawler and visual evidence

The live crawl used the pre-#1533 QA tooling at `f7c1f77f8f9abbe97b156e757c987b8dee0b2cb4` and a
private Playwright 1.64.1 client pin. This owner-approved choice did not
change the repository's dependencies, the shipped application, or the image.
The request guard and native findings remained enabled. Document retirement
follows the earlier crawler version; no export download was admitted. The
private proxy measured 54 estimate HTTP 200 responses from
0.007 to 98.646 seconds (median
0.205 seconds). Some screenshots show a pending result.
The known cold-start estimate latency is tracked for after rc.3 in [#1558].

Native read-only results: 768 done,
214 not applicable, and
39 listed. Listed writes and external actions
were not exercised. Native captures at 390/1600/1920/3840:
416, 416, 416, 416, respectively.
The original test installation was restored after the visual and tree checks.

## Published prerelease

The annotated `v0.24.0-rc.3` tag resolves to `1318e5c0cf9397eeb55fd9e8307c09cca91f5f96`.
The published image is `sha256:11d44addbd1506f446dd4e52ceea6dc29a082621c54871af2df9c827f36d2a2d`.
Exact-main CI Preflight and CodeQL passed. The version aliases, `dev`, and both
revision aliases resolve to that digest. The stable release and `latest` did
not move. This is not the final v0.24.0 release.

## Deployed browser coverage

The published image completed all 42 read-only crawl chunks, with Admin last.
The crawler reported 40 targets, 1,021 states, and 1,832 distinct captures:
458 at each of 390, 1600, 1920 and 3840 px. No request was blocked and no
write was admitted. The two disk-sync confirmations were shown and dismissed
without sending a request. All 17 errors not tagged as known by the crawler
were variants of the existing Heat Map accessibility issue [#1110].

Representative deployed Topology captures at 1600 and 3840 px were inspected,
including hover, node and bundle pins, and cable inspectors with PHY lane
rows. On November 28 ET, the owner also checked hover in a headed browser on
the deployed twin. The screenshots show the tooltips working (#1465).

## Deployment notes

- November 28, 2026, 7:59:06 PM ET. Alex VM: configured SSH key mode flagged by the #1450 startup check.
  The check first shipped in rc.2, which this installation skipped when it
  upgraded from rc.1. At about 8:20 PM ET, the parent resolved the warning with
  owner-authorized `chmod 600`. Ownership remained root, the check returned no
  warnings, and the containers remained healthy.
- `SHIP1559` admitted only the Paramiko `_check_banner` EBADF chain and the
  `AttributeError` records that followed a command deadline for the same SSH
  target in the same refresh. `BUSY503` admitted only the structured inventory
  `GET` HTTP 503 busy response and the matching History source rejection within
  three seconds. The deployed examination recorded one such inventory response
  at 4:03:41.195 PM ET (52,786.972 ms) and one matching History event. No other
  5xx or traceback was admitted by these log exceptions.

## Known issues and accepted observations

| Item | Observed effect | Disposition |
| --- | --- | --- |
| [#1110] | Some heatmap bay tiles have accessible names that omit visible label text. | The deployed crawl reproduced this known accessibility issue. Some affected states were not tagged as known in the crawler. |
| [#1103] | Heatmap colours can overstate narrow temperature differences, and tile text can be hard to read. | Known heatmap findings remained in the deployed crawl. |
| [#1558] | Snapshot export estimates can be slow on large enclosures after startup. | Open; not fixed in this prerelease. |
| [#1559] | A timed-out SSH command can leave later commands in its batch reporting the wrong failure reason. A related banner traceback can appear in the log. | Only the recorded banner and same-refresh post-timeout signatures were accepted; open for the next candidate. |
| Inventory busy response ([#1144]) | Inventory can return a retryable HTTP 503 while a refresh is in progress. | Only the exact inventory response was accepted. Other server errors are distinct. |
| [#1560] | History can reject that busy inventory read and skip a capture. | Accepted only when correlated with an inventory busy reply; open for the next candidate. |
| [#1561] | Topology wiring checks can repeat the same "not read" explanation for many cables or PHYs. | Open; group identical explanations without hiding individual warnings. |
| [#1562] | The Topology inspector displays the error-log read time in UTC while the page header uses local time. | Open; use the same time display in both places. |

[#1103]: https://github.com/gcs8/truenas-jbod-ui/issues/1103
[#1110]: https://github.com/gcs8/truenas-jbod-ui/issues/1110
[#1144]: https://github.com/gcs8/truenas-jbod-ui/issues/1144
[#1558]: https://github.com/gcs8/truenas-jbod-ui/issues/1558
[#1559]: https://github.com/gcs8/truenas-jbod-ui/issues/1559
[#1560]: https://github.com/gcs8/truenas-jbod-ui/issues/1560
[#1561]: https://github.com/gcs8/truenas-jbod-ui/issues/1561
[#1562]: https://github.com/gcs8/truenas-jbod-ui/issues/1562
