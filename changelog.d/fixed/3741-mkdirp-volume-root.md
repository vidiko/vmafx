- **Core:** `mkdirp()` parses the Windows volume root before the prefix walk,
  so it no longer calls `mkdir` on a UNC server name, the `\\?\` namespace
  marker or `\\?\UNC\server`. A plain UNC path (`\\server\share\leaf`) and an
  extended-length path (`\\?\C:\...`, `\\?\UNC\server\share\...`) start at the
  volume root. A path that is only its root returns 0 when the one lookup of
  that root finds a directory; a missing root fails with the lookup errno and a
  root that is not a directory with `ENOTDIR`. A path that starts with two
  separators but has no complete root (`\\`, `\\server`, `\\server\`, `\\?\`,
  `\\?\UNC\server`) and a device path (`\\.`, `\\.\`, `\\.\C:\dir`,
  `\\.\pipe\name`) now fail with `EINVAL` before any lookup. Extended-length
  support covers drive and UNC roots; a complete volume GUID root
  (`\\?\Volume{GUID}\`) is outside it and fails with `EINVAL` too.
  `test_mkdirp_root_lookups` pins the lookups and creates of these cases over a
  fake filesystem, including the extended-length UNC form and the spelling of
  each created leaf; `test_mkdirp` covers the refusals and a tree created
  through an extended-length drive path; `test_mkdirp_unc` creates a tree
  through the local administrative share. It enumerates `\\localhost\<drive>$\*`
  with `FindFirstFileW()` before looking up the temporary directory. Only
  `ERROR_FILE_NOT_FOUND` counts as an empty enumeration. If enumeration is
  denied, the test looks up the known directory and exits 77 only if that
  lookup reports `ERROR_ACCESS_DENIED` or `ERROR_BAD_NET_NAME`. Any other
  lookup error fails. A root error that directly reports an unavailable share,
  host or network also exits 77. Other
  enumeration errors, a failed `FindClose()` and any lookup error after an
  answered enumeration fail the test
  (issue 3741, PR 3725;
  [mkdirp.cpp](core/src/feature/mkdirp.cpp),
  [test_mkdirp.c](core/test/test_mkdirp.c),
  [test_mkdirp_root_lookups.c](core/test/test_mkdirp_root_lookups.c),
  [test_mkdirp_unc.c](core/test/test_mkdirp_unc.c)).
