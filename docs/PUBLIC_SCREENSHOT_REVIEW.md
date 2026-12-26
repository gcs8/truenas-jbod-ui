# Public screenshot exact-byte review

The [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/51933046829) checked out `f54548477c42b4ff98dd9a23534fc39671861c96` and captured each image twice with the pinned Playwright 1.65.2 Linux image, a 1920 × 1080 viewport and reduced motion. Chromium reported Liberation Sans and WenQuanYi Zen Hei Mono. For each image the two captures, download, docs copy and wiki copy are byte-identical.

Source revision: `f6a98ba77184da806f291d7a0122a61ca87dba7f`

Source artifact SHA-256: `17e8569fe01b95895cf4cb321fc3bc0fb4d6a8ea51bf9b6eeae82708903b0e99`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3990 | 1213735 | `b41b4c6957584e696c9c3e259e7c1ee12491ccfc615eb2e64886a5b51c05d90e` | PASS |
| `public-demo-history.png` | 1920 × 3779 | 1059625 | `767614b6af022b9c0380dd05cce373adc3398738a82d9d767dc48c321f222eeb` | PASS |

Reviewed December 26, 2026, in full and section by section beside the v0.24.8 images, with a pixel comparison. Both saved copies show `0.24.9`. Only two places differ from the v0.24.8 images: the version, and **SMART Status at capture**, which now says `PASSED` instead of the pool's word `ONLINE`. Both show synthetic identifiers and telemetry. No private addresses, paths or credentials are visible.

- **Overview:** The chassis shows bays 00 through 59, with 47 disks and 13 empty bays. The details, controller trace and multipath panels agree on the selected bay, 57. HBA 0 lists 28 active and 17 passive bays, HBA 1 lists 45. The 15 other bays, 13 empty ones and bays 58 and 59, are in the inventory map. Disk names in the bays end in an ellipsis, as before. No panel is clipped.
- **History:** The five temperature samples end at 30 C, matching slot 57. The weekly read and write deltas are legible even though the lifetime counter lines look flat at this scale. The yearly rates match the lifetime values over 587 days. Timestamps and legends fit. These images do not test interaction.

Final pixel verdict: `PASS`

Review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
