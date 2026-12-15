# Public screenshot exact-byte review

The [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/49653398044) checked out `0a0bccf0d1e57c5bbcefc1dc14c8279249e3fd6a` and captured each image twice with the pinned Playwright 1.65.2 Linux image, a 1920 × 1080 viewport and reduced motion. Chromium reported Liberation Sans and WenQuanYi Zen Hei Mono. For each image the two captures, download, docs copy and wiki copy are byte-identical.

Source revision: `f21e32f381fc2fdf04a83c0667abc479ef44aaab`

Source artifact SHA-256: `25d89a086de0903d220577b942acd8a2759ee12c481b82a84e2549ce2201fb0b`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3945 | 1135250 | `27902d9feadf4125d75dd82c93f693ad0eaa102097147bfa3d483185ab29a44a` | PASS |
| `public-demo-history.png` | 1920 × 3779 | 982723 | `0c11e8a2d913f317b01dd0e08e4d7a458ff99db0046e8320889e5ce59dbe1a77` | PASS |

Reviewed December 15, 2026. Both saved copies show `0.24.6`. Compared with v0.24.5, only 60 pixels in a 7 × 12 box at the last version digit changed in each image. Both show synthetic identifiers and telemetry, with no visible private addresses, paths or credentials.

- **Overview:** Slot 57 matches the selected bay and the active and passive paths. The controller maps fit bay numbers 00 through 59 and both show **Not read** for expander and SES details. Compact bay labels and firmware summaries use ellipses. The full controller values fit their cards.
- **History:** The five temperature samples end at 30 C, matching the selected disk. The lifetime counter lines look flat at this scale. The totals, deltas, timestamps and legend fit without overlap. Neither page shows a rendering error. These images do not test interaction.

Final pixel verdict: `PASS`

Review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
