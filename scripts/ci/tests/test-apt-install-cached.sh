#!/usr/bin/env bash
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2

# Tests for scripts/ci/apt-install-cached.sh against a stub sudo: the package
# list, apt arguments, retry config and archive cache round trip must reach
# apt, and bad usage, a missing list or an apt failure must fail the step.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
script="${APT_INSTALL_CACHED_SCRIPT:-$here/../apt-install-cached.sh}"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
pass=0
fail=0

real_rm="$(command -v rm)"
real_cp="$(command -v cp)"
export real_rm real_cp
mkdir -p "$tmp/bin" "$tmp/cloud"
# Only fixtures and the utilities they need are visible to the helper.
# Wrapper scripts, not symbolic links, so the fixture also runs where links are refused.
for tool in awk bash cat grep id mkdir timeout xargs; do
  cat >"$tmp/bin/$tool" <<WRAP
#!/bin/sh
exec "$(command -v "$tool")" "\$@"
WRAP
  chmod +x "$tmp/bin/$tool"
done
cat >"$tmp/bin/rm" <<'STUB'
#!/usr/bin/env bash
echo "rm $*" >>"$STUB_LOG"
exec "$real_rm" "$@"
STUB
cat >"$tmp/bin/cp" <<'STUB'
#!/usr/bin/env bash
echo "cp $*" >>"$STUB_LOG"
exec "$real_cp" "$@"
STUB
cat >"$tmp/bin/sudo" <<'STUB'
#!/usr/bin/env bash
echo "sudo $*" >>"$STUB_LOG"
exec "$@"
STUB
cat >"$tmp/bin/tee" <<'STUB'
#!/usr/bin/env bash
echo "tee $*" >>"$STUB_LOG"
cat >>"$STUB_LOG"
STUB
cat >"$tmp/bin/chown" <<'STUB'
#!/usr/bin/env bash
echo "chown $*" >>"$STUB_LOG"
STUB
cat >"$tmp/bin/apt-get" <<'STUB'
#!/usr/bin/env bash
echo "apt-get $*" >>"$STUB_LOG"
case " $* " in
*" update "*)
  if [ -e "$APT_SOURCES_DIR/microsoft-prod.list" ] || [ -e "$APT_SOURCES_DIR/azure-cli.sources" ]; then
    echo "refusing refresh: Microsoft/Azure sources remain" >&2
    exit 91
  fi
  if [ -n "${STUB_APT_UPDATE_FAIL:-}" ]; then exit 100; fi
  ;;
*" install "*)
  if [ -n "${STUB_APT_FAIL:-}" ]; then exit 100; fi
  : >"$APT_ARCHIVE_DIR/fresh.deb"
  ;;
esac
STUB
cat >"$tmp/bin/apt-cache" <<'STUB'
#!/usr/bin/env bash
echo "apt-cache $*" >>"$STUB_LOG"
[ "$*" = policy ] || exit 99
echo '     release o=UbuntuVendor,a=noble'
case "${STUB_APT_POLICY:-ubuntu}" in
missing) exit 0 ;;
delayed)
  updates=$(grep -c '^apt-get .* update$' "$STUB_LOG")
  if [ "$updates" -eq 1 ]; then exit 0; fi
  ;;
esac
echo '     release v=26.04,o=Ubuntu,a=resolute'
STUB
cat >"$tmp/cloud/cloud-init" <<'STUB'
#!/usr/bin/env bash
echo "cloud-init $*" >>"$STUB_LOG"
exit "${STUB_CLOUD_EXIT:-0}"
STUB
chmod +x "$tmp/bin/"{rm,cp,sudo,tee,chown,apt-get,apt-cache} "$tmp/cloud/cloud-init"

reset() {
  rm -rf "$tmp/runner" "$tmp/archives" "$tmp/log" "$tmp/sources" "$tmp/sources.list"
  mkdir -p "$tmp/runner" "$tmp/archives" "$tmp/sources"
  : >"$tmp/log"
}

seed_sources() {
  printf 'deb [arch=amd64] https://packages.microsoft.com/ubuntu/24.04/prod noble main\n' >"$tmp/sources/microsoft-prod.list"
  printf 'URIs: https://packages.microsoft.com/repos/azure-cli/\n' >"$tmp/sources/azure-cli.sources"
  printf 'deb https://apt.repos.intel.com/oneapi all main\n' >"$tmp/sources/oneAPI.list"
  printf 'URIs: http://azure.archive.ubuntu.com/ubuntu/\nSuites: noble\nEnabled: yes\n' >"$tmp/sources/azure-ubuntu.sources"
}

call_helper() {
  local stub_path="$tmp/bin"
  if [ -z "${STUB_NO_CLOUD:-}" ]; then
    stub_path="$tmp/cloud:$stub_path"
  fi
  PATH="$stub_path" STUB_LOG="$tmp/log" APT_ARCHIVE_DIR="$tmp/archives" \
    APT_SOURCES_LIST="$tmp/sources.list" APT_SOURCES_DIR="$tmp/sources" bash "$script" "$@"
}

run() { # $1 label, $2 expected rc, rest: script args
  local label="$1" want="$2" rc=0
  shift 2
  RUNNER_TEMP="$tmp/runner" call_helper "$@" >"$tmp/stdout" 2>"$tmp/stderr" || rc=$?
  if [ "$rc" -eq "$want" ]; then
    echo "ok   $label (rc=$rc)"
    pass=$((pass + 1))
  else
    echo "FAIL $label: expected rc=$want got rc=$rc" >&2
    fail=$((fail + 1))
  fi
}

check() { # $1 label, $2 grep pattern, $3 optional log file name
  if grep -q -- "$2" "$tmp/${3:-log}"; then
    echo "ok   $1"
    pass=$((pass + 1))
  else
    echo "FAIL $1: no '$2' in ${3:-log}" >&2
    fail=$((fail + 1))
  fi
}

check_count() { # $1 label, $2 expected count, $3 grep pattern, $4 optional log file name
  local count
  count=$(grep -c -- "$3" "$tmp/${4:-log}") || [ "$?" -eq 1 ]
  if [ "$count" -eq "$2" ]; then
    echo "ok   $1 ($count)"
    pass=$((pass + 1))
  else
    echo "FAIL $1: expected $2 got $count" >&2
    fail=$((fail + 1))
  fi
}

kept() {
  if [ -f "$tmp/$2" ]; then
    echo "ok   $1"
    pass=$((pass + 1))
  else
    echo "FAIL $1: $2 removed" >&2
    fail=$((fail + 1))
  fi
}

refute() { # $1 label, $2 grep pattern that must not be in the log
  if grep -q -- "$2" "$tmp/log"; then
    echo "FAIL $1: unexpected '$2' in log" >&2
    fail=$((fail + 1))
  else
    echo "ok   $1"
    pass=$((pass + 1))
  fi
}

first_line() { # $1 grep pattern; prints the first matching log line number, nothing when absent
  local hit
  if hit="$(grep -n -m 1 -- "$1" "$tmp/log")"; then
    printf '%s\n' "${hit%%:*}"
  fi
}

check_before() { # $1 label, $2 earlier grep pattern, $3 later grep pattern
  local first second
  first="$(first_line "$2")"
  second="$(first_line "$3")"
  if [ -n "$first" ] && [ -n "$second" ] && [ "$first" -lt "$second" ]; then
    echo "ok   $1"
    pass=$((pass + 1))
  else
    echo "FAIL $1: '$2' (line ${first:-none}) not before '$3' (line ${second:-none})" >&2
    fail=$((fail + 1))
  fi
}

rm_ms_re='^rm -f -- .*microsoft-prod\.list$'
rm_azure_re='^rm -f -- .*azure-cli\.sources$'
apt_refresh_re='^apt-get --error-on=any -o Acquire::Retries=30 update$'
cloud_re='^cloud-init status --wait$'
missing_index='^apt-install-cached: no Ubuntu package index after refresh and one retry; apt sources listed above (ADR-3660)$'

printf '# comment\npkg-a\npkg-b\n' >"$tmp/list.txt"

# Positive: list installed with extra args, cache restored and saved back.
reset
seed_sources
mkdir -p "$tmp/runner/apt-archives"
: >"$tmp/runner/apt-archives/cached.deb"
run "install with warm cache" 0 install "$tmp/list.txt" --no-install-recommends
check "retry config written" 'Acquire::Retries "30"'
check_before "install drops Microsoft source before refresh" "$rm_ms_re" "$apt_refresh_re"
check_before "install drops Azure CLI source before refresh" "$rm_azure_re" "$apt_refresh_re"
check "apt index refresh ran" "$apt_refresh_re"
kept "oneAPI source retained" sources/oneAPI.list
kept "Ubuntu Azure mirror retained" sources/azure-ubuntu.sources
check "packages and args reach apt" '^apt-get install -y --no-install-recommends pkg-a pkg-b$'
refute "comment line not installed" 'install.*# comment'
check "cache restored before install" "^cp -f $tmp/runner/apt-archives/cached.deb $tmp/archives/$"
if [ -f "$tmp/runner/apt-archives/fresh.deb" ]; then
  echo "ok   new archives saved to cache"
  pass=$((pass + 1))
else
  echo "FAIL new archives not saved to cache" >&2
  fail=$((fail + 1))
fi

# Boundary: cold cache, nothing to restore, install still runs.
reset
run "install with cold cache" 0 install "$tmp/list.txt"
refute "no restore from empty cache" "^cp -f $tmp/runner/apt-archives/"
check "cold install reaches apt" '^apt-get install -y pkg-a pkg-b$'

# configure writes the config only.
reset
run "configure only" 0 configure
check "configure writes retry config" '80ci-retries'
refute "configure does not touch apt" 'apt-get'

# Planted Azure mirror and positive first policy check.
reset
seed_sources
printf 'deb-src https://managed.example/ubuntu noble main\n# deb http://ignored.example/ noble main\n' >"$tmp/sources.list"
run "refresh only" 0 refresh
check "refresh writes retry config" 'Acquire::Retries "30"'
check_before "refresh drops Microsoft source before refresh" "$rm_ms_re" "$apt_refresh_re"
check_before "refresh drops Azure CLI source before refresh" "$rm_azure_re" "$apt_refresh_re"
kept "class B: refresh keeps Ubuntu Azure mirror" sources/azure-ubuntu.sources
kept "main sources file retained" sources.list
check "class B: dropped Microsoft path and URI named" '^apt-install-cached: dropped .*/microsoft-prod\.list (https://packages\.microsoft\.com/ubuntu/24\.04/prod)$' stdout
check "class B: Ubuntu URI listed" '^apt-install-cached: URIs: http://azure\.archive\.ubuntu\.com/ubuntu/$' stdout
check "main sources file path listed" '^apt-install-cached: .*/sources\.list$' stdout
check "main deb-src line listed" '^apt-install-cached: deb-src https://managed\.example/' stdout
check "deb822 suite listed" '^apt-install-cached: Suites: noble$' stdout
check "deb822 enabled field listed" '^apt-install-cached: Enabled: yes$' stdout
check_count "comment excluded from listing" 0 'ignored\.example' stdout
check_count "first Ubuntu policy checked" 1 '^apt-cache policy$'
check_count "first Ubuntu index needs one update" 1 "$apt_refresh_re"
check_count "first Ubuntu index needs no cloud-init" 0 "$cloud_re"
refute "refresh does not install packages" 'apt-get install'

# Negative and recovered Ubuntu policy after a successful update.
reset
seed_sources
STUB_APT_POLICY=missing STUB_CLOUD_EXIT=2 run "missing Ubuntu index" 69 refresh
check "missing Ubuntu index named" "$missing_index" stderr
check_count "missing Ubuntu index lists sources three times" 3 '^apt-install-cached: .*/azure-ubuntu\.sources$' stdout
check_count "missing Ubuntu index updates twice" 2 "$apt_refresh_re"
check_count "missing Ubuntu index waits once for cloud-init" 1 "$cloud_re"
check "cloud-init wait status preserved" '^apt-install-cached: cloud-init status --wait exited 2$' stdout

reset
STUB_APT_POLICY=delayed run "retry recovers Ubuntu index" 0 refresh
check_count "recovery checks policy twice" 2 '^apt-cache policy$'
check_count "recovery updates twice" 2 "$apt_refresh_re"

reset
STUB_APT_POLICY=missing STUB_NO_CLOUD=1 run "missing Ubuntu index without cloud-init" 69 refresh
check "missing index without cloud-init named" "$missing_index" stderr
check "empty source listing printed" '^apt-install-cached: no apt source files found$' stdout
check_count "without cloud-init still updates twice" 2 "$apt_refresh_re"
check_count "cloud-init absent from PATH" 0 "$cloud_re"

# A mixed URI file must be dropped even when its first host is allowed.
reset
printf 'URIs: https://archive.ubuntu.com/ubuntu/\n https://evil.example/apt/\n' >"$tmp/sources/mixed.sources"
printf 'URIs: https://ports.ubuntu.com/ubuntu-ports https://snapshot.ubuntu.com/ubuntu/\n' >"$tmp/sources/allowed.sources"
printf 'deb https://archive.ubuntu.com.evil.example/ubuntu noble main\n' >"$tmp/sources/unknown.list"
printf '# deb https://evil.example/apt noble main\n' >"$tmp/sources/comment-only.list"
run "classify all source URIs" 0 refresh
check "mixed continuation URI forces drop" '^apt-install-cached: dropped .*/mixed\.sources (https://archive\.ubuntu\.com/ubuntu/ https://evil\.example/apt/)$' stdout
check "unknown third-party host forces drop" '^apt-install-cached: dropped .*/unknown\.list (https://archive\.ubuntu\.com\.evil\.example/ubuntu)$' stdout
kept "all keep-list hosts retained" sources/allowed.sources
kept "source without URI retained" sources/comment-only.list

# GitHub-hosted images name a local mirror list in ubuntu.sources (job logs
# show "Get:1 file:/etc/apt/apt-mirrors.txt Mirrorlist"); EC2 arm64 images
# use regional ports mirrors. Both must survive the filter.
reset
printf 'http://azure.archive.ubuntu.com/ubuntu/\tpriority:1\n# comment\nhttps://archive.ubuntu.com/ubuntu/\tpriority:2\nhttps://security.ubuntu.com/ubuntu/\tpriority:3\n' >"$tmp/apt-mirrors.txt"
printf 'Types: deb\nURIs: mirror+file:%s/apt-mirrors.txt\nSuites: resolute\n' "$tmp" >"$tmp/sources/ubuntu.sources"
printf 'http://azure.archive.ubuntu.com/ubuntu/\nhttps://evil.example/apt/\n' >"$tmp/bad-mirrors.txt"
printf 'URIs: mirror+file://%s/bad-mirrors.txt\n' "$tmp" >"$tmp/sources/bad-mirror.sources"
printf 'URIs: mirror+file:%s/absent-mirrors.txt\n' "$tmp" >"$tmp/sources/absent-mirror.sources"
printf '# only a comment\n\n' >"$tmp/empty-mirrors.txt"
printf 'URIs: mirror+file:%s/empty-mirrors.txt\n' "$tmp" >"$tmp/sources/empty-mirror.sources"
printf 'URIs: mirror+https://archive.ubuntu.com/mirrors.txt\n' >"$tmp/sources/remote-mirror.sources"
printf 'deb ftp://archive.ubuntu.com/ubuntu noble main\n' >"$tmp/sources/ftp.list"
printf 'deb http://us-west-2.ec2.ports.ubuntu.com/ubuntu-ports/ resolute main\n' >"$tmp/sources/ec2-ports.list"
run "classify mirror lists and regional ports mirrors" 0 refresh
kept "hosted runner: local mirror list of Ubuntu hosts retained" sources/ubuntu.sources
kept "EC2 arm64 regional ports mirror retained" sources/ec2-ports.list
check "mirror list path listed" '^apt-install-cached: mirror list .*/apt-mirrors\.txt$' stdout
check "mirror list entry listed" '^apt-install-cached:   https://security\.ubuntu\.com/ubuntu/' stdout
check_count "mirror list comment not listed" 0 '^apt-install-cached:   # comment' stdout
check "mirror list with a foreign host dropped" '^apt-install-cached: dropped .*/bad-mirror\.sources (mirror+file://' stdout
check "missing mirror list dropped" '^apt-install-cached: dropped .*/absent-mirror\.sources (mirror+file:' stdout
check "missing mirror list named in listing" '^apt-install-cached: mirror list .*/absent-mirrors\.txt missing$' stdout
check "mirror list without URIs dropped" '^apt-install-cached: dropped .*/empty-mirror\.sources (mirror+file:' stdout
check "remote mirror list dropped" '^apt-install-cached: dropped .*/remote-mirror\.sources (mirror+https://archive\.ubuntu\.com/mirrors\.txt)$' stdout
check "non-HTTP scheme dropped" '^apt-install-cached: dropped .*/ftp\.list (ftp://archive\.ubuntu\.com/ubuntu)$' stdout

# Negative cases.
reset
run "missing list" 66 install "$tmp/nope.txt"
refute "missing list stops before apt" 'apt-get'
run "no arguments" 64
run "unknown subcommand" 64 upgrade
run "install without list" 64 install
run "configure with extra argument" 64 configure extra
run "refresh with extra argument" 64 refresh extra
run "drop-sources with extra argument" 64 drop-sources extra
reset
STUB_APT_UPDATE_FAIL=1 run "refresh index failure fails the step" 100 refresh
check_count "failed update is not retried by helper" 1 "$apt_refresh_re"
reset
STUB_APT_FAIL=1 run "apt install failure fails the step (xargs 123)" 123 install "$tmp/list.txt"
reset
rc=0
(
  unset RUNNER_TEMP
  call_helper install "$tmp/list.txt"
) >/dev/null 2>&1 || rc=$?
if [ "$rc" -ne 0 ]; then
  echo "ok   unset RUNNER_TEMP fails (rc=$rc)"
  pass=$((pass + 1))
else
  echo "FAIL unset RUNNER_TEMP passed" >&2
  fail=$((fail + 1))
fi

echo "$pass passed, $fail failed"
[ "$fail" -eq 0 ]
