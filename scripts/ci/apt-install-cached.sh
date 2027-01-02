#!/usr/bin/env bash
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
#
# Install an apt package list on a GitHub runner, reusing the .deb archive
# that actions/cache restores under $RUNNER_TEMP/apt-archives.
#
#   apt-install-cached.sh configure
#       write the retry/timeout apt config only (for steps that add a repo
#       before installing)
#   apt-install-cached.sh drop-sources
#       remove source files with hosts outside the CI keep-list
#   apt-install-cached.sh refresh
#       configure retries, list and filter sources, and verify an Ubuntu index
#   apt-install-cached.sh install LIST [APT_ARGS...]
#       refresh the package lists, restore the archive cache, install every
#       non-comment line of LIST, and copy the archives back for the save step
#
# This script is kept instead of cache-apt-pkgs-action because that action
# skips and ignores apt index refresh errors on GitHub runners, restores
# packages without running their install scripts, and runs unsigned prebuilt
# binaries; see docs/adr/3609-keep-apt-cache-sweep.md for the revisit trigger.
set -euo pipefail

privilege=()
if ((EUID != 0)); then
  privilege=(sudo)
fi
readonly -a privilege
readonly sources_dir="${APT_SOURCES_DIR:-/etc/apt/sources.list.d}"
readonly sources_list="${APT_SOURCES_LIST:-/etc/apt/sources.list}"
# ADR-3660: Ubuntu archives and repositories installed by CI before a later refresh.
# The wildcards cover regional mirrors (azure.archive.ubuntu.com on GitHub-hosted
# runners, <region>.ec2.archive.ubuntu.com and <region>.ec2.ports.ubuntu.com on EC2).
readonly -a keep_hosts=(
  archive.ubuntu.com '*.archive.ubuntu.com' security.ubuntu.com
  ports.ubuntu.com '*.ports.ubuntu.com' snapshot.ubuntu.com
  apt.repos.intel.com apt.llvm.org
)

usage() {
  echo "usage: $0 configure | drop-sources | refresh | install LIST [APT_ARGS...]" >&2
  exit 64
}

write_apt_config() {
  printf 'Acquire::Retries "30";\nAcquire::http::Timeout "30";\nAcquire::https::Timeout "30";\nAPT::Keep-Downloaded-Packages "true";\n' |
    "${privilege[@]}" tee /etc/apt/apt.conf.d/80ci-retries >/dev/null
}

list_mirror_lists() {
  local uri list
  while IFS= read -r uri; do
    [[ $uri == mirror+file:* ]] || continue
    list=$(mirror_list_path "$uri")
    if [[ -f $list ]]; then
      printf 'apt-install-cached: mirror list %s\n' "$list"
      awk '!/^[[:blank:]]*(#|$)/ { print "apt-install-cached:   " $0 }' <"$list"
    else
      printf 'apt-install-cached: mirror list %s missing\n' "$list"
    fi
  done < <(source_uris "$1")
}

list_sources() {
  local source found=0
  for source in "$sources_list" "$sources_dir"/*.list "$sources_dir"/*.sources; do
    [[ -f $source ]] || continue
    found=1
    printf 'apt-install-cached: %s\n' "$source"
    awk 'tolower($0) ~ /^[[:blank:]]*(deb(-src)?[[:blank:]]|uris:|suites:|enabled:)/ {
      print "apt-install-cached: " $0
    }' <"$source"
    list_mirror_lists "$source"
  done
  if ((found == 0)); then
    printf 'apt-install-cached: no apt source files found\n'
  fi
}

source_uris() {
  case $1 in
    *.list)
      awk '/^[[:blank:]]*deb(-src)?[[:blank:]]/ {
        sub(/#.*/, "")
        sub(/^[[:blank:]]*deb(-src)?[[:blank:]]+/, "")
        sub(/^\[[^]]*\][[:blank:]]*/, "")
        if (NF) print $1
      }' <"$1"
      ;;
    *.sources)
      awk '
        { sub(/\r$/, "") }
        /^#/ { next }
        /^[[:space:]]*$/ { in_uris = 0; next }
        /^[^[:blank:]]/ {
          in_uris = (tolower($0) ~ /^uris:/)
          if (in_uris) sub(/^[^:]+:/, "")
        }
        in_uris { for (i = 1; i <= NF; i++) print $i }
      ' <"$1"
      ;;
  esac
}

# GitHub-hosted runner images point ubuntu.sources at a local mirror list
# (URIs: mirror+file:/etc/apt/apt-mirrors.txt); the first field of each entry
# is a URI. Both mirror+file:/path and mirror+file:///path name the same file.
mirror_list_path() {
  local path=${1#mirror+file:}
  if [[ $path == //* ]]; then
    path=${path#//}
  fi
  printf '%s\n' "$path"
}

mirror_list_uris() {
  awk '!/^[[:blank:]]*(#|$)/ { print $1 }' <"$1"
}

keep_host_uri() {
  local uri="$1" host pattern
  [[ $uri =~ ^https?://([^/?#]+) ]] || return 1
  host=${BASH_REMATCH[1]##*@}
  host=${host%%:*}
  host=${host,,}
  for pattern in "${keep_hosts[@]}"; do
    if [[ $host == "$pattern" || ($pattern == \*.* && $host == *"${pattern:1}") ]]; then
      return 0
    fi
  done
  return 1
}

# A local mirror list is kept only when it exists, names at least one URI and
# every URI passes the keep-list. A remote list (mirror+http, mirror+https,
# mirror://) cannot be read before the refresh, so it is dropped like any other
# unknown source.
keep_mirror_list() {
  local list entry found=0
  list=$(mirror_list_path "$1")
  [[ -f $list ]] || return 1
  while IFS= read -r entry; do
    keep_host_uri "$entry" || return 1
    found=1
  done < <(mirror_list_uris "$list")
  ((found == 1))
}

keep_uri() {
  if [[ $1 == mirror+file:* ]]; then
    keep_mirror_list "$1"
    return
  fi
  keep_host_uri "$1"
}

drop_sources() {
  local source uris uri
  for source in "$sources_dir"/*.list "$sources_dir"/*.sources; do
    [[ -f $source ]] || continue
    uris=$(source_uris "$source")
    [[ -n $uris ]] || continue
    while IFS= read -r uri; do
      if ! keep_uri "$uri"; then
        "${privilege[@]}" rm -f -- "$source"
        printf 'apt-install-cached: dropped %s (%s)\n' "$source" "${uris//$'\n'/ }"
        break
      fi
    done <<<"$uris"
  done
}

update_apt_lists() {
  drop_sources
  "${privilege[@]}" apt-get --error-on=any -o Acquire::Retries=30 update
}

has_ubuntu_index() {
  LC_ALL=C apt-cache policy | grep -E '^[[:blank:]]*release[[:blank:]]+([^,]*,)*o=Ubuntu(,|$)' >/dev/null
}

refresh_apt_lists() {
  local cloud_status=0
  list_sources
  write_apt_config
  update_apt_lists
  if has_ubuntu_index; then
    return 0
  fi

  list_sources
  if command -v cloud-init >/dev/null; then
    timeout 60 cloud-init status --wait || cloud_status=$?
    printf 'apt-install-cached: cloud-init status --wait exited %d\n' "$cloud_status"
  fi
  update_apt_lists
  if ! has_ubuntu_index; then
    list_sources
    echo "apt-install-cached: no Ubuntu package index after refresh and one retry; apt sources listed above (ADR-3660)" >&2
    exit 69
  fi
}

install_list() {
  local list="$1"
  shift
  if [ ! -f "$list" ]; then
    echo "apt-install-cached: no package list: $list" >&2
    exit 66
  fi
  local cache="${RUNNER_TEMP:?RUNNER_TEMP is not set}/apt-archives"
  local archives="${APT_ARCHIVE_DIR:-/var/cache/apt/archives}"
  refresh_apt_lists
  mkdir -p "$cache"
  if compgen -G "$cache/*.deb" >/dev/null; then
    "${privilege[@]}" cp -f "$cache"/*.deb "$archives/"
  fi
  # A slow mirror keeps bytes flowing, so apt's own timeouts never fire
  # (#3965). Bound each attempt with a hard timeout and retry: the next
  # attempt re-resolves the mirror instead of crawling on a slow one.
  local attempt
  for attempt in 1 2 3; do
    if timeout 600 "${privilege[@]}" apt-get install -y $(grep -v '^#' "$list") "$@"; then
      break
    fi
    if [ "$attempt" -lt 3 ]; then
      printf 'apt-install-cached: install attempt %d of 3 failed; retrying\n' "$attempt" >&2
    else
      printf 'apt-install-cached: install failed after 3 attempts\n' >&2
      exit 65
    fi
  done
  if compgen -G "$archives/*.deb" >/dev/null; then
    "${privilege[@]}" cp -f "$archives"/*.deb "$cache/"
    "${privilege[@]}" chown -R "$(id -u):$(id -g)" "$cache"
  fi
}

if [ $# -lt 1 ]; then
  usage
fi
case "$1" in
  configure)
    [ $# -eq 1 ] || usage
    write_apt_config
    ;;
  drop-sources)
    [ $# -eq 1 ] || usage
    drop_sources
    ;;
  refresh)
    [ $# -eq 1 ] || usage
    refresh_apt_lists
    ;;
  install)
    [ $# -ge 2 ] || usage
    shift
    install_list "$@"
    ;;
  *)
    usage
    ;;
esac
