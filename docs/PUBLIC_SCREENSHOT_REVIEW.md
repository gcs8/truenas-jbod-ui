# Public screenshot exact-byte review

The [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/49441632789) checked out `ccfba70a09e7ca9f774554d8c42df28b2e73410c` and captured each image twice using the pinned Playwright 1.65.2 Linux image, a 1920 × 1080 viewport, and reduced motion. The browser reported Liberation Sans and WenQuanYi Zen Hei Mono. Both PNGs matched their recorded SHA-256 sums, both captures, and all four checked-in documentation and wiki copies.

Source revision: `ea8ce58331c86bd1325c905732b2e871cc45864f`

Source artifact SHA-256: `76c7ec1c9b95459d58cb0a276fa6009d10284244d12be232e250a107a297fd48`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3945 | 1135205 | `9fa58309ac7aa0ba79b7f08e572528bc637a42a08f665592092788e13ecd0879` | PASS |
| `public-demo-history.png` | 1920 × 3779 | 982680 | `c0f52cb2337a6a3d9b10ab322e46cfab8a9719d00507678fb40c9e0b84b9fc36` | PASS |

Both exact images were inspected on December 14, 2026. The overview and History pages show `0.24.5`. Since v0.24.4 the rendered demo changed only in its version and build identity; a pixel comparison with the v0.24.4 images differs only in an 8 × 12 pixel box at the version number in each image, so the layout matches: all 60 bay numbers in the Connections maps sit inside their maps without clipping, and both controllers show **Not read** for expander and SES details. The History charts and counters render without visible errors. Both images use synthetic identifiers and telemetry. This review does not establish interactive behavior.

Final pixel verdict: `PASS`

Review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
