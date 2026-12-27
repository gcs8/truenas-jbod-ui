# Public screenshot exact-byte review

The [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/52068343186) checked out `40538e203e3718c1bf7421ae4f70fa73d9a92b09` and captured each image twice with the pinned Playwright 1.65.2 Linux image, a 1920 × 1080 viewport and reduced motion. Chromium reported Liberation Sans and WenQuanYi Zen Hei Mono. For each image the two captures, download, docs copy and wiki copy are byte-identical.

Source revision: `3170a427b671b0de614dc8f088cfb8c2f99de22a`

Source artifact SHA-256: `5f71e2d0419065f998077599c6f1a4bd862f2219cd29b96e385d7543535c90c5`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3990 | 1213540 | `e9fe77525490079fa33be4e3f58a16fc18c7b741411cf740789d367d7796bd6a` | PASS |
| `public-demo-history.png` | 1920 × 3779 | 1059426 | `01e910610c63e6498886c580215fca89ded9b0a9dd910c5c6c4523d42f3ad91d` | PASS |

Reviewed December 27, 2026, in full, with a pixel comparison against the v0.24.9 images. Both saved copies show `0.24.10`. Nothing else differs: in each image, only 134 pixels in the last digits of the version changed. So the observations below, made on the v0.24.9 images, still apply. Both show synthetic identifiers and telemetry. No private addresses, paths or credentials are visible.

- **Overview:** The chassis shows bays 00 through 59, with 47 disks and 13 empty bays. The details, controller trace and multipath panels agree on the selected bay, 57. HBA 0 lists 28 active and 17 passive bays, HBA 1 lists 45. The 15 other bays, 13 empty ones and bays 58 and 59, are in the inventory map. Disk names in the bays end in an ellipsis, as before. No panel is clipped.
- **History:** The five temperature samples end at 30 C, matching slot 57. The weekly read and write deltas are legible even though the lifetime counter lines look flat at this scale. The yearly rates match the lifetime values over 587 days. Timestamps and legends fit. These images do not test interaction.

Final pixel verdict: `PASS`

Review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
