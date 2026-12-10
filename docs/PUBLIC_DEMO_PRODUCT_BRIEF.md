# Public demo product brief

## Purpose

The public demo lets a prospective operator inspect the enclosure UI without connecting a storage system. It is a single self-contained HTML file served by GitHub Pages. The file also opens directly from disk.

The demo answers a narrow question: does the physical enclosure view, slot detail, saved-view selector, history panel, heat map, and read-only fabric summary make sense before installation?

The separate [setup builder](SETUP_PACKAGE.md) is built for the same Pages site. Its inputs, generated ZIP and publication checks are independent of this demo fixture.

## Audience

The intended reader runs or evaluates direct-attached storage and wants to see the operator workflow first. The demo is also the public fixture used by maintainers for screenshot, accessibility, desktop-layout, and Pages publication checks.

It is not a remote administration console. Do not use it to judge whether a specific chassis, controller, disk, multipath layout, or account policy is supported.

This is a desktop operator application. Mobile and tablet layouts are unsupported. A page that happens to render on a phone or tablet is incidental behavior, not a product capability, compatibility promise, or release gate.

## Included interactions

The checked artifact supports these offline actions:

- select the 60-bay enclosure and two saved or virtual views;
- select populated and empty slots with pointer or keyboard input;
- inspect model, serial, pool, temperature, and topology fields;
- open the preloaded history panel and change its metric or time window;
- turn on heat-map mode and scrub the preloaded timeline;
- open the read-only Storage Fabric summary that explains why live refresh is unavailable.

The checked-in artifact does not have **Open full page** yet; it arrives with
the next release's demo rebuild. That build adds a Connections summary link to
the full Storage Fabric page with Storage Lanes, Impact Map, Physical Trace,
Disk Path and Topology. The page shows which controller reaches each bay and
whether that member is active or passive. Expanders, SES enclosures, cables and
PHYs read as not read. It cannot refresh, read SMART from a host, or rename
equipment.

The artifact makes no API request. Refresh, setup, export, disk-sync, mapping, locator, and LED controls are absent, disabled, or hidden. Browser tests fail if an offline interaction contacts another origin or exposes an actionable live-only control.

## Deliberate omissions

The demo excludes all credentials, target addresses, SSH material, operator configuration, history databases, logs, caches, backup data, and live discovery results. It also excludes current target health, write authorization, and support claims for any private deployment.

A successful demo check proves only that the checked public fixture renders and behaves as documented. It does not prove a production deployment, live TrueNAS response, or hardware compatibility.

## Fixture strategy

`tests/fixtures/public_demo/public_demo.json` is the only data input. The next stable build includes a system selector for TrueNAS CORE, TrueNAS SCALE and QuantaStor HA. Each system has its own enclosure layouts, saved views, SMART details and sample history. The two HA head selections show the same shared disks, not two independent sets.

The CORE top-loader also opens the full Storage Fabric page. It shows the two controller path groups and the active and passive members of the saved bays. Expanders, SES enclosures, cable routes and PHYs were not captured, so the page reports them as not read and draws no hop or cable between a controller and a bay. Other enclosures and systems do not get this page.

The project owner chose to mirror a real deployment's hardware: chassis geometry, drive models, capacities, vdev layout and known path wiring. Every identifier, name, serial, address and telemetry value is synthetic. The 6048R and 2028R profiles stand in for the unconfirmed SCALE and QuantaStor chassis faces; the fixture omits unverified pool memberships and cable routes.

`app/services/public_demo_fixture.py` rejects unknown fields and values that do not match the fixture contract. `scripts/build_public_demo.py` ignores ambient app configuration and local runtime state. `scripts/public_demo_inputs.py` declares the complete source graph. The generated artifact embeds a hash for every declared input.

## Source and build identity

The banner shows two different identities:

- `Source revision` is the full Git commit that contains the declared demo inputs.
- `Build ID` is a deterministic SHA-256 fingerprint of that revision and the declared input hashes.

The leading source-parity manifest also records the artifact hash and the combined source/output hash. `scripts/check_public_demo_artifact.py` checks every field and requires the recorded source revision to be an ancestor of the current checkout. By default it reads the declared inputs at that recorded revision, so a pull request that changes a demo input still passes as long as the artifact is an exact build of the commit it records. With `--require-current`, used when a release is cut, it also rejects any declared input changed after that revision.

Between stable releases the checked-in demo trails `main`; prereleases do not rebuild it.
A stable release uses two PRs. The first freezes the version and demo inputs and
is squash-merged into `main`. The second is artifact-only: it rebuilds the HTML
with `--source-revision` set to that squash commit and records the screenshot
review. PR CI requires the recorded revision to be reachable from the PR base,
so a commit that exists only on the release branch cannot supply the demo.
`scripts/validate_release_wrap.py <version> --public-demo-only` checks the
artifact and screenshot review before tagging.

## Screenshot provenance

`scripts/capture_public_demo_screenshots.js` opens only `public-demo/index.html` through `file://`. It blocks and records non-file requests, uses fixed desktop viewports and reduced motion, and writes two PNGs:

- `public-demo-overview.png`
- `public-demo-history.png`

`docs/images/screenshots/manifest.json` records the source artifact hash, source revision, image dimensions, byte counts, and SHA-256 values. The Wiki copies must be byte-identical. The capture script leaves pixel review at `PENDING`; a reviewer changes it to `PASS` only after inspecting the exact recorded bytes.

[`PUBLIC_SCREENSHOT_REVIEW.md`](PUBLIC_SCREENSHOT_REVIEW.md) records the exact
hashes and final pixel decision for the checked-in images.

## Supported desktop browser and layout matrix

The supported public-demo browser is the current stable Chrome channel used by GitHub's hosted Ubuntu runner. The artifact is also checked with bundled Playwright Chromium during local development when Chrome is unavailable. Firefox and WebKit are not release gates for this static demo.

The browser suite checks these literal viewports:

| Viewport | Purpose |
|---|---|
| 1280 by 720 | Short desktop layout |
| 1920 by 1080 | Standard wide desktop layout |

The same suite checks the 640-CSS-pixel layout equivalent of a 1280-pixel desktop window at 200 percent browser zoom, keyboard focus, accessible names, reduced-motion preference, visible focus, page overflow, same-origin requests, console errors, file mode, and a Pages-style `/truenas-jbod-ui/` subpath. It does not test or claim phone or tablet support. The product makes no promise for obsolete browsers or script-disabled mode.

The artifact has no local asset or API dependency to fail at runtime. The static
checker rejects a new `src`, stylesheet, media, or frame reference, and the
browser gate requires zero file-mode requests. Source-parity and deployment
tests reject malformed, missing, changed, oversized, or non-HTML artifact bytes
before publication.

## Build and local verification

Build `public-demo/index.html` using [Public demo rebuild](RELEASE_CHECKLIST.md#public-demo-rebuild).
In the artifact PR, check the reviewed bytes against the frozen inputs without rewriting the file:

```bash
python3 scripts/build_public_demo.py --output public-demo/index.html --check
python3 scripts/check_public_demo_artifact.py public-demo --require-current
```

The screenshot and documentation gates are separate:

```bash
node scripts/capture_public_demo_screenshots.js
python3 scripts/check_public_screenshots.py
python3 scripts/check_public_docs.py
```

Do not set screenshot pixel review to `PASS` before reviewing the exact PNG hashes.

A capture on a host workstation is not byte-reproducible: the demo page falls
back to the platform fonts, so a Windows or macOS capture produces a different
page height and different PNG bytes. Recapture only through the pinned Linux
path in [`SCREENSHOT_CAPTURE.md`](SCREENSHOT_CAPTURE.md).

## Publication and readback

A pull request and a push to `main` verify bytes but do not publish Pages. A maintainer must run `.github/workflows/publish-public-demo.yml` with `workflow_dispatch` after the reviewed commit merges.

The workflow records `${GITHUB_SHA}` and the checked artifact SHA-256 before upload. After deployment, `scripts/check_public_demo_deployment.py` fetches the anonymous Pages URL with bounded retries and requires an exact byte match. A Chrome check then loads the deployed subpath, reloads it, confirms visible provenance, and rejects failed or cross-origin requests.

`public-demo/llms.txt` is a hand-maintained documentation index at the Pages root, not a demo build input or generated asset. The docs checker validates its links, and the workflow records its separate SHA-256 and reads back its exact anonymous text bytes. Editing the index does not rebuild the demo or invalidate screenshot provenance.

The Wiki has its own manual publication gate. Pages success does not publish Wiki changes, and Wiki success does not publish Pages.

## Revert and republish

If Pages readback fails, stop. Do not edit the deployed artifact in place.

1. Keep the failed deployment run and exact hashes as evidence.
2. Revert the bad source or artifact commit through a reviewed pull request.
3. Run the local artifact, docs, screenshot, and browser gates against the revert candidate.
4. Merge only after fresh exact-head checks.
5. Run the Pages workflow manually at the new `main` commit.
6. Require the post-deploy exact-byte and browser jobs to pass.

The release checklist includes a local revert simulation. It materializes the chosen known-good commit in a temporary worktree, runs the artifact checker there, and removes the worktree. The simulation proves that the selected repository state can rebuild and verify. It does not change Pages.
