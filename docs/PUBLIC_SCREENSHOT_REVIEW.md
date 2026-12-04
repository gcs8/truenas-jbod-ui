# Public screenshot exact-byte review

The [pinned tooling qualification](https://github.com/gcs8/truenas-jbod-ui/actions/runs/46800217458) and the [release recapture](https://github.com/gcs8/truenas-jbod-ui/actions/runs/47254770098) each captured both images twice with byte-identical results. The recapture checked out `96818f87bfaefa71f58e953291456dc207ce2f28` and used the pinned Playwright 1.65.1 Linux image, `file://`, UTC, a 1920 × 1080 viewport, and reduced motion. The browser reported Liberation Sans and WenQuanYi Zen Hei Mono. The downloaded PNGs matched their recorded SHA-256 sums and both capture runs.

Source revision: `cfa5be00098425f8c8dc8bcff30b2ac3179c6f5d`

Source artifact SHA-256: `7a350ed821597aa430965a311871c414b6a2195f3784c6c1b597da4478398de5`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 × 3722 | 1127250 | `ef6ce830394c5e2b49bc99347376a954703b4b0ba5d675fe3f2424395d04eb18` | PASS |
| `public-demo-history.png` | 1920 × 3779 | 982532 | `6c6162b72827bd927d59df7f3921486e1e2ddc8c85dea58e8b6cbf9e20f5fd0e` | PASS |

Both PNGs show v0.24.1, an offline saved copy, and synthetic identifiers and telemetry. The setup link uses the app's underlined accent style. Slot 57 is selected consistently in the bay map, details, and history. The overview retains controller, active/passive path, and bay membership evidence; both controllers report expander and SES/MPR enclosure details as **Not read**. History shows five samples over seven days, temperature and read/write charts, and no recent events.

The maintainer passed both exact images on December 3, 2026, at about 10:20 PM ET. No private identifier or credential is visible. The compact inventory mini-map can clip the rightmost bay digits; the main map shows the complete labels. Compact trace labels may use ellipses. The screenshots do not establish interactive behavior.

Final pixel verdict: `PASS`

Review applies to these exact bytes only. Recapture resets the manifest to `PENDING` and requires a new review.
