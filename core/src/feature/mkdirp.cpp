/*
 * SPDX-License-Identifier: MIT
 */

//
// mkdirp.cpp
//
// Original C implementation: Copyright (c) 2013 Stephen Mathieson, MIT licensed.
// C++23 conversion: Copyright 2026 Lusoris (ADR-0731 / cpp23 Wave 3 part B).
//
// Migration note (ADR-0731):
//   - `git mv mkdirp.c mkdirp.cpp` preserves blame.
//   - The public C API `mkdirp()` is unchanged; mkdirp.h declares it under
//     `extern "C"` so every C caller links without modification.
//   - `path_normalize` is rewritten using `std::string`, eliminating the
//     manual `strdup` + pointer arithmetic and the two separate `free()` calls
//     that the C version required for both success and goto-fail paths.
//   - RAII (`std::string`) replaces the `goto fail` cleanup pattern, making
//     every exit path — including early returns — leak-free by construction.
//   - Recursion replaced with an iterative prefix-walk (Power of 10 #1;
//     adversarial review 2026-05-28 finding #11).
//   - `nullptr` replaces `NULL` in C++ code.
//   - `std::string_view` is used for the normalized path to avoid copies when
//     finding the last separator.
//

#include <cerrno>
#include <cstring>
#include <string>
#include <string_view>

#ifndef _WIN32
#include <sys/stat.h>
#include <unistd.h>
#endif

#include "compat/path_utf8.h"
#include "mkdirp.h"

namespace
{

#ifdef _WIN32
constexpr char kPathSep = '\\';

[[nodiscard]] constexpr bool is_path_separator(char ch) noexcept
{
    return ch == '/' || ch == '\\';
}

[[nodiscard]] constexpr bool starts_unc_prefix(std::string_view path, std::size_t pos) noexcept
{
    return pos == 0 && path.size() > 1 && is_path_separator(path[0]) && is_path_separator(path[1]);
}

[[nodiscard]] constexpr bool is_drive_letter(char ch) noexcept
{
    return (ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z');
}

/* One past the last character of the component that starts at `start`: the
 * separator that ends it, or the end of the path. */
[[nodiscard]] constexpr std::size_t component_end(std::string_view path, std::size_t start) noexcept
{
    const std::size_t separator = path.find(kPathSep, start);
    return separator == std::string_view::npos ? path.size() : separator;
}

/* Returned by volume_root_end() for a path that starts with two separators
 * but holds no complete volume root. */
constexpr std::size_t kInvalidRoot = std::string_view::npos;

/* `C:\\` at pos. */
[[nodiscard]] constexpr bool starts_drive_root(std::string_view path, std::size_t pos) noexcept
{
    return path.size() >= pos + 3 && is_drive_letter(path[pos]) && path[pos + 1] == ':' &&
           is_path_separator(path[pos + 2]);
}

/* `\\\\?\\`, the extended-length prefix; the caller checked the separator pair. */
[[nodiscard]] constexpr bool starts_extended_prefix(std::string_view path) noexcept
{
    return path.size() >= 4 && path[2] == '?' && is_path_separator(path[3]);
}

/* `\\\\.` alone or followed by a separator, the Win32 device namespace;
 * the caller checked the separator pair.  `\\\\.name\\share` is a UNC
 * server name, not a device path. */
[[nodiscard]] constexpr bool starts_device_prefix(std::string_view path) noexcept
{
    return path.size() >= 3 && path[2] == '.' && (path.size() == 3 || is_path_separator(path[3]));
}

/* `\\\\?\\UNC\\` in any case; the caller checked `\\\\?\\`. */
[[nodiscard]] constexpr bool starts_extended_unc(std::string_view path) noexcept
{
    return path.size() >= 8 && (path[4] == 'U' || path[4] == 'u') &&
           (path[5] == 'N' || path[5] == 'n') && (path[6] == 'C' || path[6] == 'c') &&
           is_path_separator(path[7]);
}

/* One past the share of a UNC root whose server name starts at `server`, or
 * kInvalidRoot when the server or the share name is empty or missing. */
[[nodiscard]] constexpr std::size_t unc_share_end(std::string_view path,
                                                  std::size_t server) noexcept
{
    const std::size_t server_end = component_end(path, server);
    if (server_end == server || server_end == path.size())
        return kInvalidRoot;
    const std::size_t share_end = component_end(path, server_end + 1);
    return share_end == server_end + 1 ? kInvalidRoot : share_end;
}

/* One past the volume root of a normalized path, the shortest prefix mkdirp()
 * may look up.  The root is `C:\\`, `\\\\server\\share`, `\\\\?\\C:\\` or
 * `\\\\?\\UNC\\server\\share`; the trailing separator after a UNC share is not
 * part of the root.  Returns 0 for a path without a volume root (relative,
 * drive-relative or rooted at the current drive), and kInvalidRoot for a path
 * that starts with two separators but holds no complete root: an empty or
 * missing server or share (`\\\\`, `\\\\server`, `\\\\server\\`,
 * `\\\\?\\UNC\\server\\`), an incomplete extended prefix (`\\\\?`, `\\\\?\\`,
 * `\\\\?\\C:`), an extended path that is neither a drive nor a UNC path
 * (`\\\\?\\Volume{...}\\`) or a device path (`\\\\.`, `\\\\.\\`,
 * `\\\\.\\C:\\dir`, `\\\\.\\pipe\\name`), which mkdirp() declines.  A
 * device path such as `\\\\.\\C:\\dir` can name a directory, but its root
 * is a device, not a UNC share: reading it as `\\\\server\\share` would look
 * up `\\\\.\\C:` as the share root, the wrong root.  The same directory is
 * spelled `C:\\dir` or `\\\\?\\C:\\dir`. */
[[nodiscard]] constexpr std::size_t volume_root_end(std::string_view path) noexcept
{
    if (!starts_unc_prefix(path, 0))
        return starts_drive_root(path, 0) ? 3 : 0;
    if (starts_device_prefix(path))
        return kInvalidRoot;
    if (!starts_extended_prefix(path))
        return unc_share_end(path, 2);
    if (starts_extended_unc(path))
        return unc_share_end(path, 8);
    return starts_drive_root(path, 4) ? 7 : kInvalidRoot;
}

static_assert(starts_unc_prefix(R"(\\server\share)", 0));
static_assert(volume_root_end("C:\\foo") == 3);
static_assert(volume_root_end("C:\\") == 3);
static_assert(volume_root_end(R"(\\server\share)") == 14);
static_assert(volume_root_end(R"(\\server\share\leaf)") == 14);
static_assert(volume_root_end(R"(\\?\C:\foo)") == 7);
static_assert(volume_root_end(R"(\\?\UNC\server\share\leaf)") == 20);
static_assert(volume_root_end(R"(\\?\unc\server\share)") == 20);
static_assert(volume_root_end("relative\\path") == 0);
static_assert(volume_root_end("\\rooted\\path") == 0);
static_assert(volume_root_end("C:relative") == 0);
static_assert(volume_root_end("\\\\") == kInvalidRoot);
static_assert(volume_root_end("\\\\server") == kInvalidRoot);
static_assert(volume_root_end(R"(\\server\)") == kInvalidRoot);
static_assert(volume_root_end("\\\\?") == kInvalidRoot);
static_assert(volume_root_end(R"(\\?\)") == kInvalidRoot);
static_assert(volume_root_end(R"(\\?\C:)") == kInvalidRoot);
static_assert(volume_root_end(R"(\\?\name\leaf)") == kInvalidRoot);
static_assert(volume_root_end(R"(\\?\UNC)") == kInvalidRoot);
static_assert(volume_root_end(R"(\\?\UNC\)") == kInvalidRoot);
static_assert(volume_root_end(R"(\\?\UNC\server)") == kInvalidRoot);
static_assert(volume_root_end(R"(\\?\UNC\server\)") == kInvalidRoot);
static_assert(volume_root_end("\\\\.") == kInvalidRoot);
static_assert(volume_root_end(R"(\\.\)") == kInvalidRoot);
static_assert(volume_root_end(R"(\\.\C:\child)") == kInvalidRoot);
static_assert(volume_root_end(R"(\\.\pipe\name)") == kInvalidRoot);
static_assert(volume_root_end(R"(\\.name\share\leaf)") == 13);
#else
constexpr char kPathSep = '/';

[[nodiscard]] constexpr bool is_path_separator(char ch) noexcept
{
    return ch == '/';
}
#endif

/* Look up a path prefix: 0 when it is a directory, ENOTDIR when it exists as
 * something else, or the errno of the failed lookup (ELOOP for a symbolic-link
 * loop, ENOENT for a dangling link or a missing entry). */
[[nodiscard]] static int prefix_lookup_error(const std::string &path) noexcept
{
    VmafPathInfo info{};
    const char *lookup = path.c_str();
#ifdef _WIN32
    /* _wstat64("C:") fails because the drive-relative form has no unique
     * directory entry; stat the rooted form instead. */
    std::string root;
    if (path.size() == 2 && path[1] == ':' &&
        ((path[0] >= 'A' && path[0] <= 'Z') || (path[0] >= 'a' && path[0] <= 'z'))) {
        root = std::string(1, path[0]) + ":\\";
        lookup = root.c_str();
    }
#endif
    if (vmaf_path_info_utf8(lookup, &info) != 0)
        return errno;
    return info.is_directory ? 0 : ENOTDIR;
}

/* The errno mkdirp() reports after mkdir(prefix) failed with mkdir_errno and
 * the second lookup returned lookup_error (from prefix_lookup_error()), or 0
 * when that lookup found a directory: a concurrent creator, or a scanner
 * holding the new directory, made mkdir fail after the directory existed,
 * and the walk goes on.  Only EEXIST in the middle of the path is replaced:
 * by ENOTDIR for an entry that is not a directory, as `mkdir -p` reports it,
 * or by the lookup errno for a link that does not resolve, as mkdir on the
 * next component reports it.  The leaf keeps EEXIST, as mkdir() reports it. */
[[nodiscard]] constexpr int mkdirp_error(int mkdir_errno, int lookup_error, bool mid_path) noexcept
{
    if (lookup_error == 0)
        return 0;
    if (mkdir_errno != EEXIST || !mid_path)
        return mkdir_errno;
    return lookup_error;
}

static_assert(mkdirp_error(EEXIST, 0, true) == 0);
static_assert(mkdirp_error(EACCES, 0, false) == 0);
static_assert(mkdirp_error(EEXIST, ENOTDIR, true) == ENOTDIR);
static_assert(mkdirp_error(EEXIST, ELOOP, true) == ELOOP);
static_assert(mkdirp_error(EEXIST, ENOENT, true) == ENOENT);
static_assert(mkdirp_error(EEXIST, ENOENT, false) == EEXIST);
static_assert(mkdirp_error(EACCES, ENOENT, true) == EACCES);

/*
 * Collapse consecutive path separators to a single separator.
 * Returns the normalized path, or an empty string on allocation failure.
 */
[[nodiscard]] static std::string path_normalize(std::string_view path)
{
    if (path.empty())
        return {};

    std::string out;
    out.reserve(path.size());

    std::size_t i = 0;
    while (i < path.size()) {
        const bool separator = is_path_separator(path[i]);
        out += separator ? kPathSep : path[i];
        if (separator) {
            /* A leading separator pair is structural on Windows: it starts a
             * UNC path (\\\\server\\share) or an extended-length path
             * (\\\\?\\...). Preserve the pair while still collapsing any
             * additional leading separators and all later redundant runs. */
#ifdef _WIN32
            if (starts_unc_prefix(path, i)) {
                ++i;
                continue;
            }
#endif
            while (i + 1 < path.size() && is_path_separator(path[i + 1]))
                ++i;
        }
        ++i;
    }
    return out;
}

/* One past the last character of the leaf, the last path component.  A
 * trailing separator belongs to the leaf: `file/` names the leaf `file`, so
 * mkdir on `file` is not in the middle of the path.  0 when the path holds
 * only separators. */
[[nodiscard]] static std::size_t leaf_end(const std::string &path) noexcept
{
    const std::size_t last = path.find_last_not_of(kPathSep);
    return last == std::string::npos ? 0 : last + 1;
}

/* The prefix [0, end) without trailing separators, except for a volume root
 * (`C:\\`) and the POSIX root (`/`), which keep the separator that makes them
 * rooted.  The CRT can report ENOENT for a directory named with a trailing
 * separator on legacy msvcrt builds. */
[[nodiscard]] static std::string prefix_path(const std::string &path, std::size_t end,
                                             std::size_t root_end)
{
    if (root_end > 0) {
        if (end <= root_end)
            return path.substr(0, end);
        while (end > root_end && path[end - 1] == kPathSep)
            --end;
        return path.substr(0, end);
    }
    while (end > 1 && path[end - 1] == kPathSep)
        --end;
    return path.substr(0, end);
}

#ifdef _WIN32
/* Check the volume root of a normalized path before the walk.  A volume root
 * is not a directory mkdirp() may create: `\\\\server` is a server name, not
 * a path, and `\\\\?\\` is a namespace prefix.  Returns -1 with errno set
 * when the path holds an incomplete root (EINVAL, before any lookup) or its
 * root is not a directory (the lookup errno, or ENOTDIR); 1 when the path is
 * only its root, which leaves nothing to create; else 0.  root_end receives
 * volume_root_end(path): one past the root, 0 for a path without one, or
 * kInvalidRoot for an incomplete root, when the call returns -1. */
[[nodiscard]] static int check_volume_root(const std::string &path, std::size_t leaf,
                                           std::size_t &root_end)
{
    root_end = volume_root_end(path);
    if (root_end == kInvalidRoot) {
        errno = EINVAL;
        return -1;
    }
    if (root_end == 0)
        return 0;
    const int root_err = prefix_lookup_error(path.substr(0, root_end));
    if (root_err != 0) {
        errno = root_err;
        return -1;
    }
    return leaf <= root_end ? 1 : 0;
}
#endif

} // namespace

extern "C" int mkdirp(const char *path, mode_t mode)
{
    if (!path)
        return -1;

    std::string pathname = path_normalize(path);
    if (pathname.empty())
        return -1;

    /* Iterative path-component creation (Power of 10 #1 — no recursion).
     * Walk the normalised path left-to-right, creating each prefix component
     * before attempting the final directory.  The loop stops at leaf_end():
     * a trailing separator is the leaf boundary, not a second visit to the
     * same component, so a leaf spelled with a separator is created and
     * looked up once.  It visits at most one byte per component after the
     * root; only a separator or leaf_end() does a lookup, at most one mkdir
     * and, when that mkdir fails, a second lookup (adversarial review
     * 2026-05-28 finding #11). */
    const std::size_t leaf = leaf_end(pathname);
#ifdef _WIN32
    std::size_t root_end = 0;
    const int root_status = check_volume_root(pathname, leaf, root_end);
    if (root_status != 0)
        return root_status < 0 ? -1 : 0;
#else
    constexpr std::size_t root_end = 0;
#endif
    /* The walk starts one past the root: position root_end holds the
     * separator after a UNC share, or the first character after `C:\`. */
    for (std::size_t pos = root_end + 1; pos <= leaf; ++pos) {
        if (pos < pathname.size() && pathname[pos] != kPathSep)
            continue;
        /* Create the prefix [0, pos).  An existing directory is already the
         * desired state; skip mkdir so Windows cannot report EACCES for a
         * directory another process is scanning. */
        const std::string prefix = prefix_path(pathname, pos, root_end);
        if (prefix_lookup_error(prefix) == 0)
            continue;
        const int rc = vmaf_mkdir_utf8(prefix.c_str(), mode);
        if (rc != 0) {
            const int mkdir_errno = errno;
            /* Look again: a prefix that is a directory now is accepted.
             * Otherwise the mkdir errno stands, except EEXIST in the middle
             * of the path, which mkdirp_error() replaces with the lookup
             * errno (ENOTDIR for a file, the link errno for a link that does
             * not resolve). */
            const int err = mkdirp_error(mkdir_errno, prefix_lookup_error(prefix), pos < leaf);
            if (err == 0)
                continue;
            errno = err;
            return -1;
        }
    }
    return 0;
}
