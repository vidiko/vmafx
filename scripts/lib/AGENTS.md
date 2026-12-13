# `scripts/lib/` — agent invariants

Parent: [../AGENTS.md](../AGENTS.md).

Shared Python utilities, consumed by `scripts/ci/` and (future) by
`scripts/dev/` and `.github/workflows/*.yml`. Created by
[ADR-0355](../../docs/adr/0355-symphony-agent-dispatch-infra.md);
see [Research-0091](../../docs/research/0091-symphony-spec-review.md)
for design rationale.

## Rebase-sensitive surfaces

Nothing in this directory mirrors upstream Netflix/vmaf. Rebase risk
= "internal coupling drift", not "merge conflict".

| Module | Consumers | What couples them |
| --- | --- | --- |
| `backlog_tracker.py` | `scripts/ci/agent-eligibility-precheck.py` (direct import); future state-audit / status-reporter scripts. | `BacklogItem` dataclass field names (`id` / `title` / `status` / `priority` / `pr_refs` / `raw_row`) and status enum strings (OPEN / IN_FLIGHT / DONE / CLOSED / REMOVED / BLOCKED / DEFERRED). Renames are breaking changes for every importer. |
| `backlog_tracker.py` ↔ `.workingdir/BACKLOG.md` item format | Current rows are Markdown checklists with stable backtick ID immediately after checkbox; retired pipe-table rows remain readable. | Never derive ID from list order, title text, or GitHub issue reference. Unmarked checklist item, duplicate ID, unknown status marker, checkbox/status contradiction, or existing ledger with zero items must raise `BacklogFormatError`; precheck turns that into blocking verdict. Run `python3 -m unittest scripts.lib.test_backlog_tracker scripts.ci.tests.test_agent_eligibility_precheck` after parser or schema edit. |
| `GitHubTracker._run` | Wraps `gh` CLI. | Output schema (`number / title / body / headRefName / mergedAt / state`) is `gh`-version-coupled. Pin behaviour by passing `--json` field lists explicitly; never rely on default columns. |
| `vmaftest.py` | Python tests of every suite (`ai/tests/`, `mcp-server/vmaf-mcp/tests/conftest.py`, `tools/vmaf-tune/tests/_vmaf_cli.py`, `python/test/`, `testdata/`). | The one resolver of the `vmaf` CLI a test runs: `VMAF_BIN`, `VMAF_BIN_FOR_TESTS`, then `build/`, `core/build/`, `core/build-cpu/`; a set variable naming no executable raises, never falls through; never `PATH`, never `/usr/local/bin`. `MISSING_MESSAGE` must keep matching the `fail_on_skip` patterns of `.github/test-suites.json` (`test_vmaftest.py` asserts it). Stdlib only. `scripts/ci/tests/test_tests_use_vmaf_under_test.py` refuses a `which("vmaf")` or host-install path in a test file. |
| `renovate_regex.py` | `scripts/ci/tests/test_renovate_file_patterns.py`, `test_cuda_pin_single_source.py`, `test_envtest_single_source.py`, `test_level_zero_single_source.py`. | `to_python()`: Renovate JavaScript named group `(?<x>)` -> Python `(?P<x>)`; lookbehinds untouched. One converter for every test evaluating `renovate.json` patterns; no inline `.replace("(?<"...)` copies. Stdlib only. |
| `scratch_program.py` | `core/test/test_stale_text_contract.py`, `scripts/codegen/tests/test_vmafx_api_layout.py`, `test_vmafx_api_options.py` (through `support.py`). Production cache reset: `scripts/ci/ffmpeg_patch_stack.py` (`SourceCacheReset` tests in `scripts/ci/test_ffmpeg_patch_stack.py`). Tree removal: `scripts/ci/tests/test_check_render_on_master.py`, `scripts/ci/tests/test_ffmpeg_patches_surface_check.py`. Tree and file removal: `scripts/ci/test_ffmpeg_patch_stack.py`. | `remove_program()` deletes program test built and ran, before `TemporaryDirectory` cleanup: Windows ARM64 image keeps Defender real-time protection on, fresh program held briefly after exit (WinError 5). Retry only `PermissionError`, only that file, bounded (`ATTEMPTS` x `DELAY_SECONDS`), last error raised; tries `<name>.exe` too. Never `ignore_cleanup_errors=True` instead. `remove_tree()` and `remove_file()` require caller-created, caller-owned paths with no concurrent writer. Windows only: refused unlink/rmdir gets one non-following chmod and retry for a read-only directory or single-link regular file. Skip links and reparse points. Tree walk finishes, raises first error with up to 32 later notes and an omitted count, or checks root absence with `path_absent()` (dangling link present). Stdlib only. `test_scratch_program.py` plants held unlink on Windows `rmtree` path. `ReadOnlyTreeRemoval`: read-only bit cleared, one retry, other errors raised. `GitDirectoryRemovalScan`: tracked `*.py` without inherited `GIT_*`. Flags `.git`, `*.git`, `objects` in first argument or `path=`. |
| `http_stand_in.py` | `compat/python-vmaf/tests/test_retrying_download.py`, `scripts/ci/tests/test_fetch_test_yuvs.py`, `scripts/ci/tests/test_apt_retry_window.py`. | `StandIn(statuses, body, bodies, unlisted_status)`: loopback server answering planned statuses in order, then 200; `unlisted_status` (default 200) answers paths without `bodies` entry after plan (404 = missing repository file); `requests` lists paths, `url(path)` / `base` give address. One stand-in for every download-retry test (504 before 200); no second copy in test file. Stdlib only. `test_http_stand_in.py` covers plan order, per-path body, unlisted status, shutdown. |
| `git_diagnostic.py` | `scripts/ci/check-adr-status-drift.py`, `scripts/ci/check-source-adr-citations.py`. | `git_diagnostic(output)`: first `GIT_DIAGNOSTIC_LIMIT` (2,000) characters or bytes (cut before decoding), UTF-8 with replacement, whitespace runs collapsed, empty -> `no diagnostic`. Gates keep own Git runners (output contracts differ). `test_git_diagnostic.py` refuses local copy in either gate (HISS-19). |
| `safe_subprocess.py` | Python automation under `scripts/`. | Executable allowlisted; argv/environment/cwd validated; output/runtime bounded; POSIX timeout, output-overflow, caller-cancellation cleanup own process group. Windows child starts suspended in own job object, resumed after assignment; timeout/overflow/cancellation cleanup ends job -> descendants end after leader exit; clean finish leaves job processes running. Failed job end -> RuntimeError chained to Windows error, after tree kill + reap; dead leader proves nothing about descendants. After timeout/overflow that RuntimeError = `__cause__` of `CommandTimedOut` / `CommandOutputLimitExceeded`; limit exception + partial output kept. Cancellation drain sends no signal, ends no job: termination coroutine owns TERM-then-KILL -> reused group id never signalled. Containment failure of any kind -> job ended + closed, child killed, transport closed. `scripts/__init__.py` + canonical `scripts.lib.safe_subprocess` imports -> one runtime/type identity. No raw `subprocess` call or `S603` waiver. Linux/macOS launch links kept only when trusted: root/current-user ownership, trusted directory owner, no group/other write without sticky; no group trust. macOS ACL allow -> untrusted, sticky included; ACL error -> untrusted. Non-Linux/macOS POSIX -> untrusted. Untrusted chain -> resolved-file launch; caller argv[0] kept. Windows -> resolved-file launch ([ADR-3532](../../docs/adr/3532-trusted-executable-launch-links.md)). |
| `clean-git-env.sh` | Every shell test that builds scratch git repo; `scripts/upstream-watcher/check_ffmpeg_av1_videotoolbox.sh`. | Sourced, never executed. Unsets all `GIT_*`, nulls global/system config, exports `GIT_AUTHOR_*`/`GIT_COMMITTER_*`. Hook exports `GIT_DIR` -> fixture `git config user.*` hits real `.git/config`. Never add `git config user.*`; `scripts/ci/test_git_fixture_isolation.py` scans + runs all under sentinel `GIT_DIR`. |
| `drop-git-env.sh` | `clean-git-env.sh`; `scripts/ci/upstream-ffmpeg-compat.sh`, `upstream-gstreamer-compat.sh`. | Sourced, never executed. Unsets all `GIT_*`, nothing else: for script cloning or initialising repository elsewhere without fixture identity. Hook `GIT_DIR` -> `git clone` / `git init` / `git config` write caller's repository. Isolation rule of `scripts/ci/test_git_fixture_isolation.py` accepts either helper as marker; new exception needs file, reason, expiry in `ISOLATION_EXCEPTIONS`. |

## Read-only invariant

`backlog_tracker.py` **never** writes to BACKLOG.md. Adding write
path = CLAUDE.md global-rule violation ("Read AND update local
state files" — *update* half is editorial, not automated). Genuine
machine-write need -> lands in separate module (e.g.
`backlog_writer.py`) with own ADR.

## Stdlib-only invariant

Module imports only from Python standard library
(`os`, `re`, `subprocess`, `dataclasses`, `datetime`, `pathlib`,
`json`, `typing`). Adding third-party dependency (PyYAML, Linear
SDK, etc.) = regression, two reasons:

1. Fork's CI lint profile runs against system Python; new wheels
   add wheels-cache surface, Sigstore-signing toil.
2. Point of this module = importable from any wrapper script
   without virtualenv setup.

New dep genuinely justified -> write ADR first.

## Process-execution invariant

Repository automation under `scripts/` launches external programs through
`safe_subprocess.run()` or `run_async()`. Every caller supplies executable
allowlist and receives deadline and output ceiling, using stricter explicit
values where default is not appropriate. Missing executable, malformed
argv, timeout, or output flood fails closed.
Tests that intentionally spell `subprocess` as fixture source text are not
production launch paths. See [ADR-1270](../../docs/adr/1270-bounded-process-execution.md).
Keep `scripts/__init__.py` and two-root mypy regression in
`scripts/git-hooks/test-pre-push-mypy.py`; removing either recreates
`lib.safe_subprocess` / `scripts.lib.safe_subprocess` duplicate-module failure.
Keep cancellation and fail-soft consumer cases in
`test_safe_subprocess.py` and
`scripts/ci/tests/test_agent_eligibility_precheck.py` wired to both commit and
push hooks; cancellation must terminate descendants and reap direct child
before propagating `CancelledError`, including during repeated cancellation.
Successful run -> stdin close awaited within run deadline.

## Worktree-aware path resolution

`DEFAULT_BACKLOG_PATH` walks parents to find closest
`.workingdir/BACKLOG.md`. Handles per-agent worktree case
(`<main-repo>/.claude/worktrees/agent-<id>/...`) by hopping up to
main repo root. **Don't** simplify this to
`Path.cwd().parent / ".workingdir" / "BACKLOG.md"` — breaks
worktree case silently.

## Testing

Synthetic current-schema corpus lives under `testdata/` and legacy
table shape remains covered. Run unit suite above, then smoke local
editorial ledger with:

```bash
python3 -c "
from scripts.lib.backlog_tracker import BacklogTracker, explain
bk = BacklogTracker()
print('rows:', len(bk.all()))
print('open:', len(bk.list_open()))
for tid in ['T-RC1-MASTER-GREEN', 'T-RC2-BENCH-TUNE',
            'T-RC3-MODEL-RETRAIN', 'T-FIXSWEEP-REUSE-COMPLIANCE']:
    print(tid, '→', explain(tid))
"
```

Local ledger is intentionally git-ignored, so never make current row
count CI assertion. Smoke: at least one item plus named phase-order
IDs above; 2026-09-23 migration: 22 items.
