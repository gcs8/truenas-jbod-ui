# Public screenshot exact-byte review

The [pinned tooling qualification](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46800217458) and the [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47251201079) each captured both images twice with byte-identical results. The recapture checked out `3b29baa56b1039b4fb5bdd1af7dff7f602330c62` and used the pinned Playwright 1.65.1 Linux image, `file://`, UTC, a 1920 × 1080 viewport, and reduced motion. The browser reported Liberation Sans and WenQuanYi Zen Hei Mono. The downloaded PNGs matched their recorded SHA-256 sums and both capture runs.

Source revision: `c504dda82ea919ffa8bbdf3b69158cc896c971c3`

Source artifact SHA-256: `b7f2dc9afbb7115f344b20c4a15f6e7cae2c32f91554c238b622a03d305de502`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3722 | 1124590 | `6b1363522c72be190b3129dcafea9f68e4ca074623d09fff99cf1c28497d90ce` | PASS |
| `public-demo-history.png` | 1920 × 3779 | 980043 | `ecd5d382595eeb959dddbf99313f294d8b2ba788d127b385047fe3fa5c954aad` | PASS |

Both PNGs show v0.24.1, an offline saved copy, and synthetic identifiers and telemetry. Slot 57 is selected consistently in the bay map, details, and history. The overview keeps controller, active/passive path, and bay membership evidence, and reports both expander and SES/MPR enclosure layers as **Not read** instead of drawing unverified routes. The History image shows five samples over seven days, temperature and read/write charts, and no recent events. The locate light is unavailable.

The maintainer approved both exact images on December 3, 2026, at about 9:55 PM ET. Native review found no visible private identifier or credential. The compact inventory mini-map can clip the rightmost bay digits; the main map shows the complete labels. Bay and trace labels also use ellipses. The screenshots do not establish interactive behavior.

Final pixel verdict: `PASS`

Review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
