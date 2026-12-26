- **Documented images and downloads are checked.** The docs build runs
  [`check_documented_downloads.py`](scripts/docs/check_documented_downloads.py)
  (`make docs-downloads-check`): it looks up every `ghcr.io` and `docker.io`
  reference with a tag or digest, every image whose registry and tag a page sets
  as variables for a compose file, and every GitHub release download address, in
  `README.md` and the documentation pages, and fails on one that does not
  exist or when the server cannot be reached.
