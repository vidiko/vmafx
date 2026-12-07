- Tests: the `mkdirp` unit test no longer checks a directory by name and
  then removes it by name (CodeQL `cpp/toctou-race-condition`). It now
  proves the directory exists by removing it and checking the result.
