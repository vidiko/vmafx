- Windows: `mkdirp` no longer tries to create the UNC server name. The iterative
  prefix walk now parses the volume root — `\\server\share`, `\\?\C:\` and the
  extended-length `\\?\UNC\server\share` — and starts creating components only
  after it, so paths like `\\server\share\dir` no longer fail on
  `mkdir("\\server")`; the exact root is reported as already existing, and
  incomplete UNC roots (`\\server`, `\\?\UNC\server`) are rejected with an error
  instead of success. See
  [test_mkdirp_root.cpp](https://github.com/VMAFx/vmafx/blob/master/core/test/test_mkdirp_root.cpp).
