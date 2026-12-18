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
#include "mkdirp_root.h"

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

static_assert(starts_unc_prefix("\\\\server\\share", 0));

/* A drive-relative designator can name a root, where mkdir reports EACCES. */
[[nodiscard]] constexpr bool is_drive_designator(std::string_view prefix) noexcept
{
    return prefix.size() == 2 && prefix[1] == ':' &&
           ((prefix[0] >= 'A' && prefix[0] <= 'Z') || (prefix[0] >= 'a' && prefix[0] <= 'z'));
}
static_assert(is_drive_designator("C:"));
static_assert(is_drive_designator("z:"));
static_assert(!is_drive_designator("C:\\"));
static_assert(!is_drive_designator("C"));
static_assert(!is_drive_designator("1:"));
static_assert(!is_drive_designator(":"));
static_assert(!is_drive_designator("CC"));
static_assert(!is_drive_designator("C:x"));
static_assert(!is_drive_designator(""));
#else
constexpr char kPathSep = '/';

[[nodiscard]] constexpr bool is_path_separator(char ch) noexcept
{
    return ch == '/';
}
#endif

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
     * before attempting the final directory.  Bounded by the number of '/'
     * separators, which is at most strlen(path) — statically verifiable
     * upper bound (adversarial review 2026-05-28 finding #11). */
#ifdef _WIN32
    /* Skip the structural root (drive, device or UNC server\share): it
     * already exists or must never be mkdir'ed (issue 3741). */
    const std::size_t root_end = vmaf_mkdirp::root_component_end(pathname);
    if (root_end == vmaf_mkdirp::kInvalidRoot) {
        /* "\\\\server", "\\\\server\\", "\\\\?\\UNC\\server" and unknown
         * "\\\\?\\" device forms name no usable directory: the walk must
         * never mkdir a server prefix (issue 3741, PR 3868 review). */
        return -1;
    }
    if (root_end >= pathname.size()) {
        /* The path is a structural root alone. A drive root ("X:\\",
         * "\\\\?\\C:\\") exists by construction; for the exact share root
         * ("\\\\server\\\\share") mkdir is not a valid operation, and any
         * existence probe would initiate the same SMB network access the
         * root skip exists to avoid. The caller owns the share, so the
         * walk reports success without touching the root. */
        return 0;
    }
    /* kNoRoot (0) means an ordinary relative path: the first component is
     * creatable, so the walk starts at 1 like on POSIX (a one-character
     * relative path must still reach the creation walk). */
    const std::size_t start = root_end == vmaf_mkdirp::kNoRoot ? 1 : root_end;
#else
    const std::size_t start = 1;
#endif
    for (std::size_t pos = start; pos <= pathname.size(); ++pos) {
        if (pos < pathname.size() && pathname[pos] != kPathSep)
            continue;
        /* Create the prefix [0, pos). */
        const std::string prefix = pathname.substr(0, pos);
#ifdef _WIN32
        /* A bare drive designator names that drive's current directory, which
         * can be the root when the process runs on another drive. mkdir on the
         * root reports EACCES, while the walk only tolerates EEXIST.
         * Skip creation of the drive itself (issue 3724). */
        if (is_drive_designator(prefix))
            continue;
#endif
        const int rc = vmaf_mkdir_utf8(prefix.c_str(), mode);
        if (rc != 0 && errno != EEXIST)
            return -1;
    }
    return 0;
}
