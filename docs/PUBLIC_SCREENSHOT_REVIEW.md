# Public screenshot exact-byte review

The [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/49237796027) checked out `c816d0209a7d26fb13311c5b139ef86ff6b04c77` and captured each image twice using the pinned Playwright 1.65.2 Linux image, a 1920 × 1080 viewport, and reduced motion. The browser reported Liberation Sans and WenQuanYi Zen Hei Mono. Both PNGs matched their recorded SHA-256 sums, both captures, and all four checked-in documentation and wiki copies.

Source revision: `c8db92a01a556a18fce4a5b4758d7341cbf61722`

Source artifact SHA-256: `f6a00f3764da361a7fd3c8dd7d81362575b0df6caee4a077f1f129d1e39d8951`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3945 | 1135220 | `dd83626d61d76d477af7326125cfb50c8c520ceae70160a823034490a5913771` | PASS |
| `public-demo-history.png` | 1920 × 3779 | 982689 | `c60a14412ba480df1142cc29a3ef9645ccb8e389936f3106a5ba9a9c226c587c` | PASS |

Both exact images were inspected on December 14, 2026. The overview and History pages show `0.24.3`. In the overview's Connections card, both 60-bay controller maps and the inventory map now show all 60 bay numbers inside their maps, without clipping or overlap; the third lane now wraps below the other two, so the overview is 3945 pixels tall instead of 3722 (#1781, which fixed #1770). Both controllers still show **Not read** for expander and SES details. The History charts and counters render without visible errors. Both images use synthetic identifiers and telemetry. This review does not establish interactive behavior.

Final pixel verdict: `PASS`

Review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
