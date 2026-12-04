# Public screenshot exact-byte review

The [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47433688774) checked out `68b8de64cbfaa7eeb74fae9787bc7ee58be62e0d` and captured each image twice using the pinned Playwright 1.65.1 Linux image, a 1920 × 1080 viewport, and reduced motion. The browser reported Liberation Sans and WenQuanYi Zen Hei Mono. Both PNGs matched their recorded SHA-256 sums, both captures, and the existing documentation and wiki copies.

The [source-rebind recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47444467723) checked out `e7053205e01c6ab8d9165111af264e3bd0b0be34` and reproduced both PNGs twice with the same pinned runtime and fonts. All four checked-in copies match the recapture byte for byte, so the recorded verdict still applies to the same two images.

Source revision: `46b9bcc1ebd96687f38b139238814c41b75deadf`

Source artifact SHA-256: `fcd892bc8d794b22a7f9f02dc46cf902afd1c1416c8f409430210568b3daeb9c`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3722 | 1127250 | `ef6ce830394c5e2b49bc99347376a954703b4b0ba5d675fe3f2424395d04eb18` | PASS |
| `public-demo-history.png` | 1920 × 3779 | 982532 | `6c6162b72827bd927d59df7f3921486e1e2ddc8c85dea58e8b6cbf9e20f5fd0e` | PASS |

The maintainer passed both exact images on December 4, 2026. The overview shows v0.24.1 and a readable “Build a new installation” link in the app's link style. Both controllers show **Not read** for expander and SES details; neither shows inferred front or rear positions. The History charts and counters render without visible errors. Both images use synthetic identifiers and telemetry. This review does not establish interactive behavior.

Final pixel verdict: `PASS`

Review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
