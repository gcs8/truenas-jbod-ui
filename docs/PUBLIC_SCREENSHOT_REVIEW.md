# Public screenshot exact-byte review

The [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/50805634500) checked out `8881145bb11514e206c76c6cf8097a9c41e573e8` and captured each image twice with the pinned Playwright 1.65.2 Linux image, a 1920 × 1080 viewport and reduced motion. Chromium reported Liberation Sans and WenQuanYi Zen Hei Mono. For each image the two captures, download, docs copy and wiki copy are byte-identical.

Source revision: `1873e95756b9a04c38420116331b082181d1e908`

Source artifact SHA-256: `37056d77193196821157c2f7ae99efa7d232c99718179e59f891cfc535997070`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3945 | 1135162 | `ebd1461875fc2cd83f4f8aaf0501b90af34b5688bc98164d001c8a586904e848` | PASS |
| `public-demo-history.png` | 1920 × 3779 | 982655 | `b03edc4b66900dab8a2705f7ff3adc9dedb5ab1aa8ea7a6da425df6b40ecc7aa` | PASS |

Reviewed December 21, 2026. Both saved copies show `0.24.7`. Each image differs from v0.24.6 by 73 pixels in a 7 × 12 box at the last version digit. Both show synthetic identifiers and telemetry. No private addresses, paths or credentials are visible.

- **Overview:** The chassis shows bays 00 through 59. The details, controller trace and multipath panels agree on the selected bay, 57. The smaller labels use ellipses, and the larger cards show the selected disk and controller values. No panel is clipped.
- **History:** The five temperature samples end at 30 C, matching slot 57. The weekly read and write deltas are legible even though the lifetime counter lines look flat at this scale. Timestamps and legends fit. These images do not test interaction.

Final pixel verdict: `PASS`

Review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
