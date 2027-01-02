---
section: closed
---

_Updated: 2027-01-02 (README badges keep their last value after one failed read and read stale after two in a row)._

| **T-README-BADGES-STALE-AFTER-ONE-FAILED-READ-2027-01-02** — issue [#4054](https://github.com/vidiko/vmafx/issues/4054): one failed read turned a badge `stale` only when the last good read was more than six hours old, because `STALE_AFTER` measured six hours from the recorded read time. | **FIXED on `fix/4054-readme-badge-stale-reads` ([#4056](https://github.com/vidiko/vmafx/pull/4056)).** `readme_badges.py` now records a missed-read streak in `state.json`: the first failed read keeps the last value, the second consecutive failed read shows `stale`, and a successful read clears the streak; a failed source still turns the run red. `test_readme_badges.py` adds regression tests for both cases. | [#4054](https://github.com/vidiko/vmafx/issues/4054) | [#4056](https://github.com/vidiko/vmafx/pull/4056) | 2027-01-02 | closed |
