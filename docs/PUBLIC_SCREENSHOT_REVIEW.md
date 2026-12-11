# Public screenshot exact-byte review

The [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/48740057137) checked out `a29309de6fdaa715b015b3558c4011de213b3d99` and captured each image twice using the pinned Playwright 1.65.2 Linux image, a 1920 × 1080 viewport, and reduced motion. The browser reported Liberation Sans and WenQuanYi Zen Hei Mono. Both PNGs matched their recorded SHA-256 sums, both captures, and all four checked-in documentation and wiki copies.

Source revision: `f4b51835d8ff931aedd2c47540235fb1ade2d04d`

Source artifact SHA-256: `6b5c7cf80ead56769523b3d1eba54571991964dc0c9341894a9a7b28f8d1dec4`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3722 | 1127226 | `7c9865d3af3f46abb92ef31188f802e0210778d504eba30c8976ceaf2a5a541e` | PASS |
| `public-demo-history.png` | 1920 × 3779 | 982509 | `c70041cb777a1b37b7a39f2fa76a7311a8c4e69beee43f4360cd43037e6fe06f` | PASS |

Both exact images were inspected on December 11, 2026. The overview shows `0.24.2` and a readable "Build a new installation" link in the app's link style. Both controllers show **Not read** for expander and SES details; neither shows inferred front or rear positions. The History charts and counters render without visible errors. Both images use synthetic identifiers and telemetry. This review does not establish interactive behavior.

Known pre-existing defect: in the overview's Connections card, the 60-bay mini bay map clips its right-most column and crowds adjacent chips ([#1770](https://github.com/gcs8/truenas-jbod-ui/issues/1770)). That region is pixel-identical to the v0.24.1 screenshot, so it is not a v0.24.2 regression.

Final pixel verdict: `PASS`

Review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
