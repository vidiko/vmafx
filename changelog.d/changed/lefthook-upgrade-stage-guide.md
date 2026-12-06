- The local Git hooks guide now says to run `lefthook install` once after
  pulling a change to `lefthook.yml` and names every Git hook stage that
  Lefthook manages. A hooks test fails when `lefthook.yml` declares a Git hook
  stage that the guide's upgrade paragraph does not name, so a new stage
  cannot land without the guide naming it.
