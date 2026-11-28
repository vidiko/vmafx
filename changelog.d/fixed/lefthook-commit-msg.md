- **Hooks:** run the Conventional Commits `commit-msg` stage from
  `lefthook.yml` through `scripts/git-hooks/framework-hooks.sh`, so a
  lefthook-only checkout refuses a non-conventional subject locally
  (issue 3638). Because lefthook does not shell-escape Git hook arguments in
  custom templates, `lefthook.yml` omits `{1}` and sources
  `rc: .config/lefthook/hook-args.rc` from the hook shim to export Git's
  argument as `VMAFX_GIT_HOOK_ARG1`, which the bridge validates against
  `COMMIT_EDITMSG` and `MERGE_MSG` in the worktree's Git directory (as for an
  explicit message-file argument). The job times out after 300 seconds; the rc
  file checks out with LF everywhere and a symlinked message file is refused;
  in existing checkouts that installed only some Lefthook hooks, Git has no
  `commit-msg` shim and never calls the bridge, so run `lefthook install` (or
  `lefthook install commit-msg`) once after pulling. The `commit-msg` stage
  runs only the hooks that declare it (`default_stages` in
  `.pre-commit-config.yaml`), so repository-wide checks no longer run a second
  time on the commit message.
