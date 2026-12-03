- Fix `mkdirp()` on Windows when the process runs on a different drive than
  the target path. The old walk tried to create the drive root and received
  `EACCES`. The walk now skips the bare drive designator (#3724,
  [`mkdirp.cpp`](core/src/feature/mkdirp.cpp),
  [`test_mkdirp.c`](core/test/test_mkdirp.c)).
