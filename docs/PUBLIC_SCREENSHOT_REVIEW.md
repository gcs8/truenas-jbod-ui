# Public screenshot exact-byte review

This record covers the two desktop fixture screenshots generated from `public-demo/index.html`. The repository capture script used Playwright 1.62.1 and Chromium 151.0.7922.34, `file://`, UTC, a 1920 by 1080 viewport, reduced motion, and no network access.

Source revision: `4640012c241357ad9957181489fc9eaa8b30856d`

Source artifact SHA-256: `87ef1677dd21a212fd2018ffbebb53a3aace8af2ff5cddaa2bc20542d32b79ba`

| Image | Dimensions | Bytes | SHA-256 | Pixel review |
|---|---:|---:|---|---|
| `public-demo-overview.png` | 1920 by 4092 | 1123483 | `2fa815d7e72630fa289d0420c77b25a5bba270b7d2502e4cdf6796ab23017098` | PASS |
| `public-demo-history.png` | 1920 by 4852 | 1254198 | `4efd50b6cdf04c894ce0305ae855ffd4302ba6ecc4650f4ae9e7c0337f081414` | PASS |

Both exact captures were inspected. The header and artifact show 0.23.1. The 60-bay grid, Slot 57 details, and both history charts render with synthetic fixture data. No unexpected clipping, missing panel, or private data was visible. The source revision and build ID are intentionally visible public provenance.

This approval does not require pixel equality with the v0.23.0 captures. Recapturing the unchanged v0.23.0 HTML with this runtime also changes rasterization and yields the same shorter dimensions. The demo HTML body has no changes outside version and identity fields.

Mobile and tablet layouts are unsupported and are not part of this screenshot review.

The byte checker independently verifies PNG framing, dimensions, sizes, hashes, docs/Wiki byte equality, artifact identity, source revision, and the `PASS` fields recorded here.

Final pixel verdict: `PASS`
