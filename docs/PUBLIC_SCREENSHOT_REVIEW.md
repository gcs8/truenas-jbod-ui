# Public screenshot exact-byte review

The [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52246454754) checked out `581584308d338417e67cf5be50b78fa8d77336c9` and captured each image twice with the pinned Playwright 1.65.2 Linux image, a 1920 × 1080 viewport and reduced motion. Chromium reported Liberation Sans and WenQuanYi Zen Hei Mono. For each image the two captures, download, docs copy and wiki copy are byte-identical.

Source revision: `972695b99bddb19ad36386646f98b75c89a7ed3a`

Source artifact SHA-256: `7f235cd1b5c2f2914bdf19a5558e056d5a4f9b7ff9152550345b52a4265974a6`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3990 | 1213518 | `2aaed648c508586a354f987d7c0ac27b2b276048ad60aeb2dd3240891edcd07b` | PASS |
| `public-demo-history.png` | 1920 × 3779 | 1059412 | `c18ed4cb0a60391852d4a06723e7866d4788fb637ff8034ba04ce9bb0d7c7939` | PASS |

Same bytes confirmed on December 28, 2026. Reviewed December 27, 2026, in full, with a pixel comparison against the v0.24.10 images. The capture of the first v0.24.11 freeze gave the same bytes, and both images were read in full then. Both saved copies show `0.24.11`. Nothing else differs: in each image, only pixels in the last digit of the version changed (73 above the comparison's threshold). So the observations below, made on the v0.24.9 images, still apply. Both show synthetic identifiers and telemetry. No private addresses, paths or credentials are visible.

- **Overview:** The chassis shows bays 00 through 59, with 47 disks and 13 empty bays. The details, controller trace and multipath panels agree on the selected bay, 57. HBA 0 lists 28 active and 17 passive bays, HBA 1 lists 45. The 15 other bays, 13 empty ones and bays 58 and 59, are in the inventory map. Disk names in the bays end in an ellipsis, as before. No panel is clipped.
- **History:** The five temperature samples end at 30 C, matching slot 57. The weekly read and write deltas are legible even though the lifetime counter lines look flat at this scale. The yearly rates match the lifetime values over 587 days. Timestamps and legends fit. These images do not test interaction.

Final pixel verdict: `PASS`

Review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
