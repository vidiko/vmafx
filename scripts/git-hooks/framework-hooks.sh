#!/usr/bin/env bash
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
#
# framework-hooks.sh — hand one lefthook stage to the pre-commit framework
# (ADR-1249, ADR-2012). lefthook.yml calls this file from a one-line `run:`.
#
# Why a file and not an inline `run: |` block: on Windows, lefthook v2.1.14
# starts `sh -c` through a hand-built command line and does not escape the
# script (internal/run/controller/exec/exec_windows.go builds
# `"<sh>" -c "<run>"`). The first double quote inside the script therefore
# ends the `-c` argument. The inline block failed with "unexpected end of file
# from `if' command", and a one-line command silently lost every word after
# its first quoted string. Keep double quotes out of every lefthook `run:`
# value; scripts/githooks/tests/test_install.py enforces that.
#
# Usage: framework-hooks.sh pre-commit
#        framework-hooks.sh commit-msg [MESSAGE_FILE]
#        framework-hooks.sh pre-push [REMOTE URL]   (push refs on stdin)
set -euo pipefail

# Force UTF-8 on Windows where cp1252 is default, avoiding charmap decode errors
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8

find_framework() {
  # A repository virtualenv wins over PATH: bin/ is the POSIX layout and
  # Scripts/ the one `python -m venv` creates on Windows.
  local candidate
  for candidate in .venv/bin/pre-commit .venv/Scripts/pre-commit.exe; do
    if [ -f "$candidate" ] && [ -x "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  command -v pre-commit
}

if ! fw=$(find_framework); then
  echo "VMAFx hooks: pre-commit is missing; activate the environment used by make install-hooks." >&2
  exit 1
fi
case "$fw" in
  .venv/*)
    # Same effect as activating the virtualenv. The `language: system` hooks
    # it serves, such as reuse-lint, come from the same hash lock
    # (requirements/locks/pre-commit.txt), so they resolve from here too.
    tools="$PWD/${fw%/*}"
    if command -v cygpath >/dev/null 2>&1; then
      # Under lefthook, Git Bash reports PWD as C:/...; its colon would split
      # the PATH entry in two.
      tools=$(cygpath -u "$tools")
    fi
    # On Windows, python -m venv creates python.exe in Scripts/ but not python3.exe.
    # Provide python3.exe if missing so system hooks invoking python3 resolve to .venv.
    if [ -x "$tools/python.exe" ] && [ ! -e "$tools/python3.exe" ]; then
      cp "$tools/python.exe" "$tools/python3.exe"
    fi
    PATH="$tools:$PATH"
    export PATH
    ;;
esac

# Git exports GIT_DIR (and in some versions GIT_WORK_TREE) to every hook. A hook
# entry that runs `git init` or `git config` in a scratch directory with them set
# writes into this repository instead: a test fixture set core.bare=true in the
# main checkout on 2026-11-03. Neither stage needs them, since pre-commit finds the
# repository from the working directory, which Git sets to the top level. The other
# repository-locating variables go too. Keep GIT_INDEX_FILE: a partial commit
# (`git commit <path>`) names its temporary index there, and pre-commit lists the
# staged files from it. GIT_CONFIG_PARAMETERS stays: it carries the operator's own
# `git -c` settings, which the hooks are meant to see.
unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES

physical_dir() {
  # A final marker keeps command substitution from trimming newlines in a path.
  CDPATH='' cd -P -- "$1" && pwd -P && printf .
}

resolve_commit_msg_file() {
  # lefthook cannot pass Git's hook arg through `run:` or `scripts:` safely:
  # replacer.go:75 joins {0}/{1} unescaped, build_script.go appends git args
  # unescaped, exec_unix.go runs `sh -c`, exec_windows.go builds `"<sh>" -c
  # "<run>"` without escaping, and env: values are not templated.
  # Instead, lefthook's hook.tmpl (lines 11-14 in v2.1.14 and v2.2.2) sources
  # `rc:` (`.config/lefthook/hook-args.rc`) at top level before invoking
  # lefthook, where "$1" is Git's actual hook argument as data and Git has set
  # cwd to the worktree root (githooks(5)). The rc file overwrites and exports
  # VMAFX_GIT_HOOK_ARG1; every lefthook hook invocation resyncs installed shims
  # when the lefthook.yml checksum changes.
  if [ -n "${VMAFX_GIT_HOOK_ARG1:-}" ]; then
    validate_commit_msg_file "$VMAFX_GIT_HOOK_ARG1"
    return 0
  fi
  echo "framework-hooks.sh: commit-msg needs the message file (set VMAFX_GIT_HOOK_ARG1 via rc: in lefthook.yml; an older shim lacks it, so run 'lefthook install' or let the next hook invocation resync it, or pass MESSAGE_FILE as the argument)" >&2
  exit 2
}

validate_commit_msg_file() {
  local name parent git_output expected received git_dir
  if [ -z "$1" ]; then
    echo "framework-hooks.sh: commit-msg needs the message file" >&2
    exit 2
  fi
  # Git writes one of two regular files in this worktree's git dir, so a symlink
  # is refused. Compare physical directories so a Git for Windows drive path and
  # its MSYS spelling agree.
  name=${1##*/}
  parent=${1%"$name"}
  if ! git_output=$(git rev-parse --absolute-git-dir 2>/dev/null && printf .) ||
    ! expected=$(physical_dir "${git_output%$'\n.'}" 2>/dev/null) ||
    ! received=$(physical_dir "${parent:-.}" 2>/dev/null) ||
    [[ $received != "$expected" || ! -f $1 || -L $1 ||
      ($name != COMMIT_EDITMSG && $name != MERGE_MSG) ]]; then
    git_dir=${git_output%$'\n.'}
    git_dir=${git_dir:-current worktree git dir (unavailable)}
    printf 'framework-hooks.sh: invalid commit-msg file "%s", expected COMMIT_EDITMSG or MERGE_MSG in "%s"\n' \
      "${1//$'\n'/\\n}" "${git_dir//$'\n'/\\n}" >&2
    exit 2
  fi
  msg_file=$1
}

msg_file=
stage=${1:-${stage:-}}
if [ "$stage" = commit-msg ]; then
  if [ "$#" -gt 0 ]; then
    shift
  fi
  if [ "$#" -eq 0 ]; then
    resolve_commit_msg_file
  elif [ "$#" -eq 1 ]; then
    validate_commit_msg_file "$1"
  else
    echo "framework-hooks.sh: commit-msg takes one message file, got $#" >&2
    exit 2
  fi
fi
if [ "$stage" = pre-push ]; then
  if [ "$#" -gt 0 ]; then
    shift
  fi
  if [ "$#" -eq 0 ] && [ -n "${VMAFX_GIT_HOOK_ARG1:-}" ] && [ -n "${VMAFX_GIT_HOOK_ARG2:-}" ]; then
    # lefthook.yml names no {1}/{2} placeholder (lefthook pastes them into
    # sh -c unescaped); rc: exported Git's remote name and URL as data.
    set -- "$VMAFX_GIT_HOOK_ARG1" "$VMAFX_GIT_HOOK_ARG2"
  elif [ "$#" -ne 2 ]; then
    echo "framework-hooks.sh: pre-push needs the remote name and URL (set VMAFX_GIT_HOOK_ARG1 and VMAFX_GIT_HOOK_ARG2 via rc: in lefthook.yml, run 'lefthook install' to refresh an older shim, or pass REMOTE URL), got $# arguments" >&2
    exit 2
  fi
fi
unset VMAFX_GIT_HOOK_ARG1 VMAFX_GIT_HOOK_ARG2

# Installing hook environments also drops GIT_INDEX_FILE (pre-commit/pre-commit#3609).
env -u GIT_INDEX_FILE -u GIT_DIR -u GIT_WORK_TREE -u GIT_OBJECT_DIRECTORY "$fw" install-hooks || exit 1

case "$stage" in
  pre-commit)
    exec "$fw" run
    ;;
  commit-msg)
    exec "$fw" hook-impl --config=.pre-commit-config.yaml --hook-type=commit-msg \
      --hook-dir "$(git rev-parse --git-path hooks)" -- "$msg_file"
    ;;
  pre-push)
    # hook-impl needs Git's remote arguments and the push-ref stdin to compute
    # the pushed range (ADR-1241); exec keeps stdin attached.
    exec "$fw" hook-impl --config=.pre-commit-config.yaml --hook-type=pre-push \
      --hook-dir "$(git rev-parse --git-path hooks)" -- "$@"
    ;;
  *)
    echo "framework-hooks.sh: unknown stage '$stage'; expected pre-commit, commit-msg or pre-push" >&2
    exit 2
    ;;
esac
