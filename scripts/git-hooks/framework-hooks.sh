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
  resolve_direct_run_file
}

# A direct `lefthook run commit-msg [flags] FILE` (a landing tool's commit
# message judge, an operator's check) starts no Git hook shim, so neither "$1"
# nor VMAFX_GIT_HOOK_ARG1 carries FILE. lefthook keeps it in its own argument
# list, which Linux exposes as NUL-separated data in /proc/<pid>/cmdline: the
# bridge reads it there, never through shell source (ADR-2012). Only a lefthook
# process that started this bridge, directly or through the `sh -c` it runs
# `run:` with, counts. The flags are the `lefthook run --help` set of v2.1.14
# and v2.2.2; an unknown flag stops the bridge rather than shifting FILE.
readonly LEFTHOOK_RUN_BOOL_FLAGS=' --verbose -v --force -f --all-files --no-auto-install --no-stage-fixed --no-tty --skip-lfs --fail-on-changes --no-fail-on-changes --files-from-stdin '
readonly LEFTHOOK_RUN_VALUE_FLAGS=' --colors --job --tag --command --exclude --file '

direct_run_fail() {
  printf 'framework-hooks.sh: commit-msg needs the message file (%s; as a Git hook it comes from VMAFX_GIT_HOOK_ARG1, set by rc: in lefthook.yml: an older shim lacks it, so run %s or let the next hook invocation resync it; a direct %s reads FILE from the lefthook process on Linux; or pass MESSAGE_FILE as the argument)\n' \
    "$1" "'lefthook install'" "'lefthook run commit-msg FILE'" >&2
  exit 2
}

read_proc_argv() {
  # Fills proc_argv from /proc/$1/cmdline; at most 64 words.
  local word count=0
  proc_argv=()
  [ -r "/proc/$1/cmdline" ] || return 1
  while [ "$count" -le 64 ] && IFS= read -r -d '' word; do
    proc_argv+=("$word")
    count=$((count + 1))
  done <"/proc/$1/cmdline"
  [ "$count" -ge 1 ] && [ "$count" -le 64 ]
}

find_lefthook_ancestor() {
  # Sets lefthook_pid to the lefthook process that started this bridge. Up to
  # four levels: lefthook, then the shells between it and this script.
  local pid=$PPID depth
  for depth in 1 2 3 4; do
    if ! [[ $pid =~ ^[0-9]+$ ]] || [ "$pid" -le 1 ]; then
      break
    fi
    read_proc_argv "$pid" || direct_run_fail "no readable /proc/$pid/cmdline at ancestor level $depth"
    case "${proc_argv[0]##*/}" in
      lefthook | lefthook.exe)
        lefthook_pid=$pid
        return 0
        ;;
      sh | bash | dash | ash | zsh | busybox) ;;
      *) break ;;
    esac
    pid=$(sed -n 's/^PPid:[[:space:]]*\([0-9][0-9]*\)$/\1/p' "/proc/$pid/status" 2>/dev/null) || pid=
  done
  direct_run_fail "no lefthook process started this bridge"
}

lefthook_run_flag_width() {
  # Prints how many words flag $1 takes (1, or 2 when its value is the next word).
  local name=${1%%=*}
  if [[ $LEFTHOOK_RUN_VALUE_FLAGS == *" $name "* ]]; then
    [ "$name" != "$1" ] && echo 1 || echo 2
  elif [[ $LEFTHOOK_RUN_BOOL_FLAGS == *" $name "* && $name == "$1" ]]; then
    echo 1
  else
    direct_run_fail "lefthook run flag ${name//[^A-Za-z0-9-]/?} is outside the known set or carries a value"
  fi
}

direct_run_file_word() {
  # Sets direct_word to FILE from proc_argv (`lefthook run commit-msg [flags] FILE`).
  local i=2 width total=${#proc_argv[@]} words_only=0
  local -a positional=()
  [ "${proc_argv[1]:-}" = run ] || direct_run_fail "the lefthook process is not running 'lefthook run'"
  while [ "$i" -lt "$total" ]; do
    if [ "$words_only" = 1 ] || [[ ${proc_argv[$i]} != -?* ]]; then
      positional+=("${proc_argv[$i]}")
      i=$((i + 1))
    elif [ "${proc_argv[$i]}" = -- ]; then
      words_only=1
      i=$((i + 1))
    else
      width=$(lefthook_run_flag_width "${proc_argv[$i]}") || exit 2
      i=$((i + width))
    fi
  done
  [ "${positional[0]:-}" = commit-msg ] || direct_run_fail "the lefthook process is not running the commit-msg hook"
  case "${#positional[@]}" in
    1) direct_run_fail "no message file in the lefthook run arguments" ;;
    2) direct_word=${positional[1]} ;;
    *) direct_run_fail "lefthook run takes one message file, got $((${#positional[@]} - 1))" ;;
  esac
}

resolve_direct_run_file() {
  local lefthook_pid direct_word cwd file
  local -a proc_argv=()
  find_lefthook_ancestor
  direct_run_file_word
  [ -n "$direct_word" ] || direct_run_fail "empty message file argument"
  file=$direct_word
  if [[ $file != /* ]]; then
    # A relative FILE names a path below lefthook's working directory, which
    # need not be the repository root this hook runs in.
    cwd=$(physical_dir "/proc/$lefthook_pid/cwd" 2>/dev/null) ||
      direct_run_fail "no readable working directory for lefthook process $lefthook_pid"
    cwd=${cwd%$'\n.'}
    file=${cwd%/}/$file
  fi
  if [ -L "$file" ] || [ ! -f "$file" ]; then
    direct_run_fail "lefthook run message file \"${direct_word//$'\n'/\\n}\" is missing, a symlink or not a regular file"
  fi
  msg_file=$file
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
