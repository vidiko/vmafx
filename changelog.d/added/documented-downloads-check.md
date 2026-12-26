- **Documented images and downloads are checked.** The docs build runs
  [`check_documented_downloads.py`](scripts/docs/check_documented_downloads.py)
  (`make docs-downloads-check`): it looks up every `ghcr.io` and `docker.io`
  reference with a tag or digest and every GitHub release download address in
  `README.md` and the documentation pages, with shell variables replaced by the
  values the page sets, and fails on one that does not exist or when the server
  cannot be reached.
