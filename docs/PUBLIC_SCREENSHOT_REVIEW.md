# Public screenshot exact-byte review

The [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/48867972379) checked out `c9bca1be64bcdc117c811a2ede7709b59e5cc53d` and captured each image twice using the pinned Playwright 1.65.2 Linux image, a 1920 × 1080 viewport, and reduced motion. The browser reported Liberation Sans and WenQuanYi Zen Hei Mono. Both PNGs matched their recorded SHA-256 sums, both captures, and all four checked-in documentation and wiki copies.

Source revision: `d4d0a16c0ba17e47ce4a312570d720b6afa3ecb7`

Source artifact SHA-256: `7947c61afb547b654e4b9ce2ffe163237b31091b44ad749b11240409836723f2`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3722 | 1127226 | `7c9865d3af3f46abb92ef31188f802e0210778d504eba30c8976ceaf2a5a541e` | PASS |
| `public-demo-history.png` | 1920 × 3779 | 982509 | `c70041cb777a1b37b7a39f2fa76a7311a8c4e69beee43f4360cd43037e6fe06f` | PASS |

Both exact images were inspected on December 11, 2026. They are byte-identical to an earlier capture of this release's demo built from `f4b51835`; the source change between the two revisions did not alter the rendered pages. The overview shows `0.24.2` and a readable "Build a new installation" link in the app's link style. Both controllers show **Not read** for expander and SES details; neither shows inferred front or rear positions. The History charts and counters render without visible errors. Both images use synthetic identifiers and telemetry. This review does not establish interactive behavior.

Known pre-existing defect: in the overview's Connections card, the 60-bay mini bay map clips its right-most column and crowds adjacent chips ([#1770](https://github.com/gcs8/truenas-jbod-ui/issues/1770)). That region is pixel-identical to the v0.24.1 screenshot, so it is not a v0.24.2 regression.

Final pixel verdict: `PASS`

Review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
