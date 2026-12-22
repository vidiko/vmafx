- **Dependencies:** The Pillow 13.0.0 advisory GHSA-rr9w-vmjp-9cg9, a crash in
  `ImageMath` integer division or modulo, does not affect VMAFx: no VMAFx code
  calls `ImageMath`. A dated exception keeps the lockfile scan passing. It expires on
  2027-01-16 and is removed with the update to Pillow 13.1.0. The evidence is in
  [`pillow.openvex.json`](security/vex/pillow.openvex.json).
