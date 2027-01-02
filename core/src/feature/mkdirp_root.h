/*
 * SPDX-License-Identifier: MIT
 */

//
// mkdirp_root.h
//
// Copyright 2026 Lusoris (issue 3741 / PR 3868 review round).
//
// Pure, platform-neutral parser for the "structural root" of a normalized
// Windows path: the prefix that already exists by construction and must
// never be passed to mkdir. Because it is a header of constexpr string
// functions with no platform ifdefs, it compiles — and is table-tested — on
// every platform (PR 3868 review: the root parser must be exercised by
// Linux CI too). See core/test/test_mkdirp_root.cpp.
//
// Inputs are *normalized* Windows paths: separators have been collapsed to
// '\\', but a leading pair is preserved (UNC / extended-length forms).
// Both separator spellings are accepted so the table test can name paths
// in either style.
//
// Return value of root_component_end():
//   - kNoRoot (0)      no structural root; every component is creatable
//   - kInvalidRoot     the path names no usable directory (incomplete UNC
//                      root, unknown \\?\ device form); callers must fail
//   - length L >= 2    the structural root is path.substr(0, L)
//
#ifndef VMAF_FEATURE_MKDIRP_ROOT_H_
#define VMAF_FEATURE_MKDIRP_ROOT_H_

#include <cstddef>
#include <string_view>

namespace vmaf_mkdirp
{

inline constexpr std::size_t kNoRoot = 0;
inline constexpr std::size_t kInvalidRoot = static_cast<std::size_t>(-1);

[[nodiscard]] constexpr bool is_sep(char ch) noexcept
{
    return ch == '/' || ch == '\\';
}

/* p[i] starts a drive designator "X:" (letter plus colon). */
[[nodiscard]] constexpr bool is_drive_designator(std::string_view p, std::size_t i) noexcept
{
    return i + 1 < p.size() && p[i + 1] == ':' &&
           ((p[i] >= 'A' && p[i] <= 'Z') || (p[i] >= 'a' && p[i] <= 'z'));
}

[[nodiscard]] constexpr bool starts_unc_prefix(std::string_view path) noexcept
{
    return path.size() >= 2 && is_sep(path[0]) && is_sep(path[1]);
}

/* Index one past the last non-separator character at or after @p from. */
[[nodiscard]] constexpr std::size_t component_end(std::string_view p, std::size_t from) noexcept
{
    std::size_t i = from;
    while (i < p.size() && !is_sep(p[i]))
        ++i;
    return i;
}

/* Root length of "\\?\X:[\...]" (extended-length drive form). */
[[nodiscard]] constexpr std::size_t extended_drive_root(std::string_view p) noexcept
{
    const std::size_t n = p.size();
    if (n == 4)
        return kInvalidRoot; /* "\\?\" alone names no volume. */
    if (!is_drive_designator(p, 4))
        return kInvalidRoot; /* "\\?\C:rel" is a malformed device path. */
    if (n == 6)
        return 6; /* exactly "\\?\C:" — the root covers the whole path. */
    if (!is_sep(p[6]))
        return kInvalidRoot;
    return 7; /* through the separator closing "\\?\C:\". */
}

/* Root length of "\\?\UNC\server\share[\...]" (extended-length UNC form). */
[[nodiscard]] constexpr std::size_t extended_unc_root(std::string_view p) noexcept
{
    const std::size_t n = p.size();
    if (n == 7)
        return kInvalidRoot; /* "\\?\UNC\": no server follows. */
    const std::size_t server_end = component_end(p, 8);
    if (server_end == 8)
        return kInvalidRoot; /* empty server. */
    if (server_end == n)
        return kInvalidRoot; /* "\\?\UNC\server": no share. */
    const std::size_t share_end = component_end(p, server_end + 1);
    if (share_end == server_end + 1)
        return kInvalidRoot; /* "\\?\UNC\server\": empty share. */
    return share_end == n ? n : share_end + 1;
}

/* Root length of "\\server\share[\...]". */
[[nodiscard]] constexpr std::size_t plain_unc_root(std::string_view p) noexcept
{
    const std::size_t n = p.size();
    const std::size_t server_end = component_end(p, 2);
    if (server_end == 2)
        return kInvalidRoot; /* empty server. */
    if (server_end == n)
        return kInvalidRoot; /* "\\server" or "\\server": no share. */
    const std::size_t share_end = component_end(p, server_end + 1);
    if (share_end == server_end + 1)
        return kInvalidRoot; /* "\\server\": empty share. */
    return share_end == n ? n : share_end + 1;
}

/*
 * Root lengths covered:
 *
 *   - "\\?\C:\dir\...":    the "\\?\C:\" device root.
 *   - "\\?\UNC\srv\sh\..": the "\\?\UNC\srv\sh" section; "?"/"UNC" are not
 *     a server and share, so they must be parsed explicitly.
 *   - "\\server\share\..": the "\\server\share" section. Creating
 *     "\\server" as a directory fails with a bad network path error, so
 *     the walk must start after the share.
 *   - "X:\dir\...":        the drive root "X:\" already exists.
 *
 * A path that consists of the root alone ("\\server\share", "\\?\C:\")
 * returns its full length: nothing below it to create.
 */
[[nodiscard]] constexpr std::size_t root_component_end(std::string_view path) noexcept
{
    const std::size_t n = path.size();
    if (starts_unc_prefix(path)) {
        if (n >= 3 && path[2] == '?' && (n == 3 || is_sep(path[3]))) {
            if (n == 3)
                return kInvalidRoot; /* "\\?": no device follows. */
            if (n >= 7 && path[4] == 'U' && path[5] == 'N' && path[6] == 'C' &&
                (n == 7 || is_sep(path[7])))
                return extended_unc_root(path);
            return extended_drive_root(path);
        }
        return plain_unc_root(path);
    }
    if (n >= 2 && is_drive_designator(path, 0)) {
        if (n == 2)
            return 2; /* bare drive "X:" — nothing below to create. */
        if (is_sep(path[2]))
            return 3;   /* "X:\dir" — skip the existing drive root "X:\". */
        return kNoRoot; /* "X:rel" is drive-relative: every part is creatable. */
    }
    return kNoRoot;
}

} // namespace vmaf_mkdirp

#endif /* VMAF_FEATURE_MKDIRP_ROOT_H_ */
