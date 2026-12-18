- **Core:** `mkdirp()` now skips directory prefixes that already exist and
  accepts a prefix that becomes a directory after a failed `mkdir`, so a
  Windows path walk no longer fails with `EACCES` for a drive root or a
  directory another process is scanning. A regular file in the middle of the
  path is reported as `ENOTDIR`, a symbolic link there that does not resolve
  keeps its lookup error (`ELOOP` for a loop, `ENOENT` for a dangling link),
  the leaf itself keeps `EEXIST`, also when the path ends in one or more
  separators, and any other `mkdir` failure keeps its own errno. The link
  cases are tested on POSIX only, because the tests create the links with
  `symlink()`. The prefix below a read-only directory runs in its own
  `test_mkdirp_read_only` executable, which reports a skip under root rather
  than a pass (issue 3724, PR 3725; [mkdirp.cpp](core/src/feature/mkdirp.cpp),
  [test_mkdirp.c](core/test/test_mkdirp.c),
  [test_mkdirp_read_only.c](core/test/test_mkdirp_read_only.c)).
