# Public screenshot exact-byte review

[Tooling qualification](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46800217458) and the [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46812626417) each captured both images twice with byte-identical results. The recapture checked out `6676fd832ff3205b50da3de5674e6324f08fd415` and used the pinned Playwright `v1.65.1-jammy` container, `file://`, UTC, a 1920 × 1080 viewport, and reduced motion. The font probes reported Liberation Sans and WenQuanYi Zen Hei Mono. Both downloaded pairs matched the candidate PNGs and the checked-in PNG copies; `sha256sums.txt` verified. The HTML now records a source revision on `main`; the captured PNG bytes did not change.

Source revision: `c1f369e668dfa4c3c2326707e96760abdb6d3516`

Source artifact SHA-256: `304982faf68af91fa582cb20a946397b798091bfb8573e3bdd090fb4e9dd6a07`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3403 | 1014503 | `19e020b7e7074824573f2aecc416b79264181b69554aeb6bd70a73d7884a4dd1` | PASS |
| `public-demo-history.png` | 1920 × 3438 | 879270 | `209d75e390e3f651bbae2ff0bbb4f6ecc8c3f9b3c7009803179fd2d206d17e4c` | PASS |

The image review examined both complete PNGs and native-resolution regions of the header, enclosure, selected bay, Connections, and History. Both show version `0.24.0`, an offline saved copy, and explicitly synthetic data. Slot 57 is selected and healthy in the map and details. The overview shows its saved connection trace; History shows five samples over seven days, temperature and read/write charts, and an empty Recent Events panel. The locate light is marked unavailable. The review found no visible private host, path, address, credential or real serial, and no unintended clipping or overlap. Compact bay and trace labels use ellipses; the timestamp and some sidebar labels wrap. The images do not establish button behavior.

Final pixel verdict: `PASS`

Agent vision review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
