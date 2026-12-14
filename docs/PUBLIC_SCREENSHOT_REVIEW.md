# Public screenshot exact-byte review

The [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/49294960376) checked out `d945a6f311f933bcb44cdc41740fdf8b00f2e080` and captured each image twice using the pinned Playwright 1.65.2 Linux image, a 1920 × 1080 viewport, and reduced motion. The browser reported Liberation Sans and WenQuanYi Zen Hei Mono. Both PNGs matched their recorded SHA-256 sums, both captures, and all four checked-in documentation and wiki copies.

Source revision: `9e052d87c55f06511c39b69d380bdba86d850010`

Source artifact SHA-256: `44790b959a7a770cc04552ee7b5589a6855320a18798f7d16dc856dd49637b77`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3945 | 1135067 | `5cefe9f8f2fc7ca258644338e88f9e991fd077b872c206159069d853c5418336` | PASS |
| `public-demo-history.png` | 1920 × 3779 | 982500 | `cd1255d351b6a9347f1bf7cee32e12a3a7bb0b731070a3aa54c973dafcccdd0d` | PASS |

Both exact images were inspected on December 14, 2026. The overview and History pages show `0.24.4`. Since v0.24.3 the demo inputs changed only in the version, so the layout matches the v0.24.3 images: all 60 bay numbers in the Connections maps sit inside their maps without clipping, and both controllers show **Not read** for expander and SES details. The History charts and counters render without visible errors. Both images use synthetic identifiers and telemetry. This review does not establish interactive behavior.

Final pixel verdict: `PASS`

Review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
