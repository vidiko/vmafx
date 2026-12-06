- **Core:** `mkdirp()` now skips directory prefixes that already exist and
  accepts a prefix that becomes a directory after a failed `mkdir`, so a
  Windows path walk no longer fails with `EACCES` for a drive root or a
  directory another process is scanning. A regular file in the middle of the
  path is reported as `ENOTDIR`, while the leaf itself keeps `EEXIST`
  (issue 3724, PR 3725; [mkdirp.cpp](core/src/feature/mkdirp.cpp),
  [test_mkdirp.c](core/test/test_mkdirp.c)).
