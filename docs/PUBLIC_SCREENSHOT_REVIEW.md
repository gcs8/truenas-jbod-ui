# Public screenshot exact-byte review

The [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/51255112841) checked out `d427e02ca17d4606a9ccdc52069ed8ffc34d18c7` and captured each image twice with the pinned Playwright 1.65.2 Linux image, a 1920 × 1080 viewport and reduced motion. Chromium reported Liberation Sans and WenQuanYi Zen Hei Mono. For each image the two captures, download, docs copy and wiki copy are byte-identical.

Source revision: `8dcb7869742fe5d36638292575955a69a04a5b1b`

Source artifact SHA-256: `dbfc7e2ebdfd418b50bfc4d7f093c85c6d5d2579ff583c81c35a8197ad1b994f`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3990 | 1213468 | `9802cad73159de707c649b3f8a46690b12fc47045ab9ab886e5429875e00bd4c` | PASS |
| `public-demo-history.png` | 1920 × 3779 | 1059344 | `080138e48dce7a7aabcd6666018bd96b02d0031d155a98db2d5d40ee4b8967e6` | PASS |

Reviewed December 23, 2026, in full and section by section beside the v0.24.7 images. Both saved copies show `0.24.8`. Besides the version, the bays are taller (#2028). In the overview the parts below them move down by up to 45 pixels. Both show synthetic identifiers and telemetry. No private addresses, paths or credentials are visible.

- **Overview:** The chassis shows bays 00 through 59, with 47 disks and 13 empty bays. The details, controller trace and multipath panels agree on the selected bay, 57. HBA 0 lists 28 active and 17 passive bays, HBA 1 lists 45. The 15 other bays, 13 empty ones and bays 58 and 59, are in the inventory map. Disk names in the bays end in an ellipsis, as before. No panel is clipped.
- **History:** The five temperature samples end at 30 C, matching slot 57. The weekly read and write deltas are legible even though the lifetime counter lines look flat at this scale. The yearly rates match the lifetime values over 587 days. Timestamps and legends fit. These images do not test interaction.

Final pixel verdict: `PASS`

Review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
