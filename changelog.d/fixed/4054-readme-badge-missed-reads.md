- **README badges turn stale after missed reads, not after six hours:** a failed source now keeps its last value
  for one read and reads `stale` in grey after a second failed read in a row, however long ago the last successful
  read was; the next good read clears the streak. The state records each badge's missed-read streak, and a changed
  value or streak is committed even inside the quiet window so the second failure sees the first
  ([`readme_badges.py`](scripts/ci/readme_badges.py), [`test_readme_badges.py`](scripts/ci/tests/test_readme_badges.py),
  [vidiko/vmafx#4054](https://github.com/vidiko/vmafx/issues/4054)).
