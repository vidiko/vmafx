- **Dependencies:** The Pillow 13.0.0 advisory GHSA-rr9w-vmjp-9cg9, a crash in
  `ImageMath` integer division, does not affect VMAFx: no VMAFx code calls
  `ImageMath`. Until Pillow 13.1.0 ships, a dated exception keeps the lockfile
  scan passing; the evidence is in
  [`pillow.openvex.json`](security/vex/pillow.openvex.json).
