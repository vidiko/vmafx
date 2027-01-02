- **Core:** `mkdirp()` returns `-1` with `EEXIST` when the leaf is an existing
  regular file, also when the path ends in one or more separators. It returned
  `0` before, so a `cambi` `heatmaps_path` that names a file now fails with
  `-EINVAL` at initialisation. A regular file in the middle of the path is
  reported as `ENOTDIR`, a symbolic link there that does not resolve keeps its
  lookup error (`ELOOP` for a loop, `ENOENT` for a dangling link), and any
  other `mkdir` failure keeps its own errno. The walk also skips directory
  prefixes that already exist, accepts a prefix that becomes a directory after
  a failed `mkdir`, and on Windows starts after the volume root (drive, UNC
  share or `\\?\` form), so a directory another process is scanning no longer
  fails it with `EACCES`; an incomplete root fails with `EINVAL`. The `EACCES`
  for a drive root reported in issue 3724 was already fixed by the earlier
  drive-designator skip, which the volume-root walk replaces. The link cases
  are tested on POSIX only, because the tests create the links with
  `symlink()`. The prefix below a read-only directory runs in its own
  `test_mkdirp_read_only` executable, which reports a skip under root rather
  than a pass (issue 3724, PR 3725; [mkdirp.cpp](core/src/feature/mkdirp.cpp),
  [test_mkdirp.c](core/test/test_mkdirp.c),
  [test_mkdirp_read_only.c](core/test/test_mkdirp_read_only.c),
  [test_mkdirp_root_lookups.c](core/test/test_mkdirp_root_lookups.c)).
