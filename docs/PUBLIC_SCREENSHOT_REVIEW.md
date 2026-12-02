# Public screenshot exact-byte review

[Tooling qualification](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46800217458) and [release capture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46800450961) each captured both images twice with byte-identical results. The release capture checked out `9ce459e300427f2db9256bf34d30eb954bfbf232` and used the pinned Playwright `v1.65.1-jammy` container, `file://`, UTC, a 1920 × 1080 viewport, and reduced motion. The font probes reported Liberation Sans and WenQuanYi Zen Hei Mono. Both downloaded pairs matched the candidate PNGs, and `sha256sums.txt` verified.

Source revision: `3ffa86af68178aaa1b55e99034bb04b255b19fd9`

Source artifact SHA-256: `8bdbc1bb860f6db7f52db904aa180725df55425173ea139b60411eba6006a183`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3403 | 1014503 | `19e020b7e7074824573f2aecc416b79264181b69554aeb6bd70a73d7884a4dd1` | PASS |
| `public-demo-history.png` | 1920 × 3438 | 879270 | `209d75e390e3f651bbae2ff0bbb4f6ecc8c3f9b3c7009803179fd2d206d17e4c` | PASS |

The image review examined both complete PNGs and native-resolution regions of the header, enclosure, selected bay, Connections, and History. Both show version `0.24.0`, an offline saved copy, and explicitly synthetic data. Slot 57 is selected and healthy in the map and details. The overview shows its saved connection trace; History shows five samples over seven days, temperature and read/write charts, and an empty Recent Events panel. The locate light is marked unavailable. The review found no visible private host, path, address, credential or real serial, and no unintended clipping or overlap. Compact bay and trace labels use ellipses; the timestamp and some sidebar labels wrap. The images do not establish button behavior.

Final pixel verdict: `PASS`

Agent vision review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
