---
paths:
  - scripts/ci/check-silent-revert.py
  - scripts/ci/silent-revert-allowlist.json
  - scripts/ci/tests/test_check_silent_revert.py
invariant: Measure merge result, exclude merge commits from intent, use live target tip, fail closed.
area: gates
---
<!-- markdownlint-disable MD013 MD060 -->
# check-silent-revert.py invariants (ADR-1284 / ADR-1291)

Gate reports what merge removes from target that branch never set out to touch.
Four load-bearing properties. Drop one, gate becomes decoration.

1. **Measure merge result, not branch tree.** `merge_result_tree()` runs
   `git merge-tree --write-tree base head` — tree that squash merge commits.
   `git diff base..head` is no substitute: reports every file target changed
   and branch never touched. Red on any behind branch.
2. **Intent excludes merge-commit lines.** `branch_changes()` unions diffs of
   `git rev-list --reverse --topo-order merge_base..head`, takes only rename
   pairs from merge parents that are not ancestors of the merge base to move
   earlier intent (target-side parent diffs are target work; added/removed
   lines stay excluded), records a merge-carried rename only when its old path
   belonged to the target history reachable from that parent (pairs that came
   from a skipped target parent are moved, not recorded), records a new rename
   pair only from a commit whose old path existed in the target history
   reachable from its parent, follows rename headers so an edit made before a
   rename stays attributed to the file at the branch tip, keeps the first
   mapping when a filename is reused, applies a commit's rename pairs as one
   batch so a swap keeps both directions, and follows chained mappings when
   mapping base paths to merged paths. A mapping whose old path has the same
   blob in base and merged is stale and ignored, a mapped destination that is
   gone does not fall back to a source-path shim, and a mapped source path
   still present in merged with no other base path claiming it is compared at
   its own path only when that blob is in the target's `history_blobs()` (so a
   compatibility shim is not mistaken for a stale copy). The merged-path-to-
   base-path source map is passed to `detect_rewind()`, `detect_reverse_hunk()`
   and `resurrected`, so a branch-side rename cannot hide target history at that
   source path. Target-side renames are not followed by `history_blobs()` or
   `commit_diffs()`: a target file that was fixed and later renamed there can
   still be restored under another name without a finding.
   Binary paths (Git `binary`/`-diff` attributes from the target tree via
   `--attr-source`, or NUL bytes) are skipped so raw `.yuv` fixtures do not
   appear as dropped text; only a bare `diff` attribute forces `--text` (named
   diff drivers keep Git's binary classification), and rename comparisons use
   destination attributes to match `diff_details()` (a binary-attributed source
   renamed to a text destination is still measured on the destination side).
   Gitlink entries are kept as `Subproject commit <sha>` lines; replacing a
   text file with a gitlink (or the reverse) compares both sides' content
   lines, and diff commands pin `--submodule=short --ignore-submodules=none` so
   user submodule settings cannot hide gitlink updates. Merge commits are
   excluded from line intent on purpose: conflict resolution is not branch
   work. Resolutions taken against target are what `dropped` and `resurrected`
   hunt. Never use merge commit line diffs as intent; that makes every bad
   resolution self-justifying. Both detectors then check surviving tree —
   `dropped` needs line absent from merged blob, `resurrected` absent from base
   blob. Drop that check and both fire on diff-alignment artefact: insert text
   above line, cumulative diff re-pairs line as delete plus add, no single
   commit diff shows pair.
3. **Workflow resolves live target tip.** `Silent-Revert Guard` fetches
   `github.event.pull_request.base.ref`, uses its tip. Never `base.sha` —
   `base.sha` records base branch at PR open, and defect class is target
   moving afterwards.
4. **Fail closed.** Unresolvable ref, no merge base, failed rename-origin
   `merge-base` lookup (a genuine exit 1 with no ancestor stays empty), merge
   that does not resolve cleanly, git without `merge-tree --write-tree` or
   NUL-delimited `cat-file -Z` (preflight requires git >= 2.42), or an
   unreadable `---`/`+++` diff header: all exit non-zero. Never print `clean`
   for case gate could not analyse. Every Git call strips ambient `GIT_DIR`/
   `GIT_WORK_TREE`/index/object/namespace overrides so a hook cannot redirect
   `git -C` at another repository. Decode Git's quoted and tab-suffixed paths
   so files with spaces, quotes or non-ASCII letters are never silently
   skipped. Diff commands pin `--src-prefix=a/ --dst-prefix=b/` so
   `diff.noprefix` cannot break header parsing, NUL-delimited
   `ls-tree`/`check-attr` output is read as raw bytes so carriage returns in
   names survive, and blobs/diffs are read as raw bytes split only on `\n` so
   lone carriage returns count the same on both sides. Failed
   `cat-file`/`check-attr` reads and unparseable `ls-tree` records raise
   `GitError` instead of degrading to empty/binary; `history_blobs()` uses
   bounded `safe_subprocess.run` with NUL-delimited `cat-file -Z` queries,
   validates that the response has exactly one NUL-delimited row per query in
   order, skips only a `<rev>:<path> missing` row matching that exact query,
   and accepts Git's `submodule` object-name suffix. `history_blobs()` and
   `commit_diffs()` pass `--literal-pathspecs` so glob metacharacters in a
   filename never select sibling paths, and annotation output escapes CR/LF so
   file names and report lines cannot forge workflow commands.

There are two declaration mechanisms. one-off deliberate revert declares
whole PR with `revert:` title, `reverts: #N`, or
`intentional revert: <reason>`. accepted ADR that requires restoring work
target once lost uses `silent-revert-allowlist.json`, constrained by
detector, exact path, exact full commit for `reverse-hunk`, and regex that
matches every evidence line. latter is expiring declaration, not path
suppression: remove it when finding disappears. Never add bare path or
source-tree exclusion, and never loosen entry to make new finding match.
`GENERATED_PREFIXES`
covers rendered files only; never widen it to source trees.
`is_evidence()` drops conflict markers — `0c494cca0` committed three into
`core/src/feature/cuda/integer_vif_cuda.c`, and PR deleting them reset file to
pre-marker blob.

Regression: `python3 scripts/ci/tests/test_check_silent_revert.py` (84 tests).
