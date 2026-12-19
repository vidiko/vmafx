- The [runner cleanup script](scripts/ci/free-runner-disk.sh) now frees
  the GHCup and Swift directories before GPU image builds. It refuses to
  remove SDKs outside GitHub-hosted Linux jobs.
