- **Tutorial series and first cookbook slice (#2330).**
  Five ten-minute tutorials (score a pair, compare encodes, choose a target,
  gate a build, score live) and a cookbook slice (10-bit, frame offset,
  non-420 subsampling, batch, two GPUs) now run against the fixture pair.
  Each page carries at least one `run-check` block (index pages and the
  hardware-gated two-GPU recipe are exempt); unmarked illustrative blocks
  stay illustrative. `scripts/docs/check_docs_commands.py`, wired into
  `make docs-fragments-check`, holds their structure and CI also executes
  them with `--execute`; the check fails on a duplicate block id, an
  unclosed or unsupported block, a page without a block, or a score-like
  number no recorded source pins.
