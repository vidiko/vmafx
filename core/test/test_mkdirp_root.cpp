/**
 *
 *  Copyright 2026 Lusoris.
 *
 * SPDX-License-Identifier: EUPL-1.2
 */

/* Issue 3741 / PR 3868 review round: the mkdirp structural-root parser and
 * walk are verified without touching a real filesystem or network:
 *
 *   - a table of root-parsing cases (positive, negative, boundary) runs the
 *     constexpr parser from mkdirp_root.h on every platform, so Linux CI
 *     exercises the Windows-only parsing too;
 *   - the prefix walk is verified with a mock vmaf_mkdir_utf8 that records
 *     every prefix mkdirp would create, so the tests assert exactly which
 *     prefixes the walk attempts instead of depending on whether some
 *     server name resolves (the old UNC test accepted any -1).
 *
 * The mock replaces ../src/compat/path_utf8.c, which is deliberately NOT in
 * this executable's sources (see meson.build).
 */

#include <cstddef>
#include <cstdio>
#include <string>
#include <vector>

#include "feature/mkdirp.h"
#include "feature/mkdirp_root.h"
#include "test.h"

namespace
{

/* Mock: records every prefix the walk would create, always succeeds. */
std::vector<std::string> g_mkdir_calls;

} // namespace

extern "C" int vmaf_mkdir_utf8(const char *path, mode_t /*mode*/)
{
    g_mkdir_calls.emplace_back(path);
    return 0;
}

namespace
{

struct RootCase {
    const char *path;
    const char *root; /* the expected structural root ("" = kNoRoot) */
    bool valid;       /* false = parser must reject with kInvalidRoot */
};

/* Positive, negative and boundary rows: UNC in both slash styles, server
 * only, trailing separator, \\?\C:\, \\?\UNC\, drive roots, one-character
 * relative paths and drive-relative paths. */
constexpr RootCase kRootCases[] = {
    /* Relative paths: no structural root. */
    {"a", "", true},     /* one-character relative (regression) */
    {"ab", "", true},    /* two-character relative */
    {"a/b", "", true},   /* nested relative */
    {"a/b/c", "", true}, /* deeper relative */
    {"C:rel", "", true}, /* drive-relative: creatable as-is */
    /* Drive roots. */
    {"C:", "C:", true},        /* bare drive: root alone */
    {"C:\\", "C:\\", true},    /* drive root with separator */
    {"C:\\dir", "C:\\", true}, /* boundary: component after the root */
    {"C:\\dir\\leaf", "C:\\", true},
    {"z:\\dir", "z:\\", true}, /* lowercase drive letter */
    /* Plain UNC. */
    {"\\\\server\\share", "\\\\server\\share", true},     /* root alone */
    {"\\\\server\\share\\", "\\\\server\\share\\", true}, /* trailing separator */
    {"\\\\server\\share\\dir", "\\\\server\\share\\", true},
    {"//server/share/dir", "//server/share/", true}, /* forward-slash style */
    {"\\\\", "", false},                             /* no server, no share */
    {"\\\\server", "", false},                       /* server only */
    {"\\\\server\\", "", false},                     /* server only, empty share */
    /* Extended-length device forms. */
    {"\\\\?\\C:\\", "\\\\?\\C:\\", true}, /* device root alone */
    {"\\\\?\\C:\\dir", "\\\\?\\C:\\", true},
    {"\\\\?\\C:", "\\\\?\\C:", true}, /* device root, no separator */
    {"\\\\?\\UNC\\server\\share", "\\\\?\\UNC\\server\\share", true},
    {"\\\\?\\UNC\\server\\share\\", "\\\\?\\UNC\\server\\share\\", true},
    {"\\\\?\\UNC\\server\\share\\dir", "\\\\?\\UNC\\server\\share\\", true},
    {"\\\\?", "", false},                /* device form with no volume */
    {"\\\\?\\", "", false},              /* device form with no volume */
    {"\\\\?\\UNC", "", false},           /* no server after UNC */
    {"\\\\?\\UNC\\", "", false},         /* no server after UNC */
    {"\\\\?\\UNC\\server", "", false},   /* no share */
    {"\\\\?\\UNC\\server\\", "", false}, /* empty share */
};

/* Runs every root-parsing case; returns the number of failures. */
int run_root_table(void)
{
    int fails = 0;
    for (const RootCase &c : kRootCases) {
        const std::size_t got = vmaf_mkdirp::root_component_end(c.path);
        const std::size_t want =
            c.valid ? std::string_view(c.root).size() : vmaf_mkdirp::kInvalidRoot;
        if (got != want) {
            std::fprintf(stderr, "root_component_end(%s) = %zu, want %zu\n", c.path, got, want);
            ++fails;
        }
    }
    return fails;
}

} // namespace

/*
 * Recreate the prefix walk's expected mkdir sequence with the mock. Returns
 * 0 on success, 1 on failure (message printed to stderr).
 */
namespace
{

int expect_calls(const char *path, int rc, const std::vector<std::string> &want)
{
    g_mkdir_calls.clear();
    const int got_rc = mkdirp(path, 0770);
    if (got_rc != rc || g_mkdir_calls != want) {
        std::fprintf(stderr, "mkdirp(%s) = %d with %zu calls, want %d with %zu\n", path, got_rc,
                     g_mkdir_calls.size(), rc, want.size());
        return 1;
    }
    return 0;
}

} // namespace

mu_message_t run_tests(void)
{
    extern int mu_tests_run;
    ++mu_tests_run; /* the whole binary counts as one test: table + walk */

    const int table_fails = run_root_table();
    mu_assert("mkdirp root parser table must pass", table_fails == 0);

    /* Regression: a one-character relative path must reach the walk. */
    mu_assert("one-character relative path creates", expect_calls("a", 0, {"a"}) == 0);
    mu_assert("drive-relative path skips the drive designator",
              expect_calls("C:rel", 0, {"C:rel"}) == 0);
#ifdef _WIN32
    mu_assert("drive path skips the drive root",
              expect_calls("C:\\dir\\leaf", 0, {"C:\\dir", "C:\\dir\\leaf"}) == 0);
    mu_assert("UNC walk starts after the share",
              expect_calls("\\\\server\\share\\dir", 0, {"\\\\server\\share\\dir"}) == 0);
    mu_assert(
        "extended-length UNC walk starts after the share",
        expect_calls("\\\\?\\UNC\\server\\share\\dir", 0, {"\\\\?\\UNC\\server\\share\\dir"}) == 0);
    mu_assert("exact UNC share root creates nothing",
              expect_calls("\\\\server\\share", 0, {}) == 0);
    mu_assert("incomplete UNC root is rejected", expect_calls("\\\\server", -1, {}) == 0);
    mu_assert("unknown device form is rejected", expect_calls("\\\\?\\foo", -1, {}) == 0);
#else
    /* The walk only applies Windows root rules under _WIN32; on POSIX a
     * backslash is an ordinary filename character, so this stays one
     * creatable component instead of producing drive-root prefixes. */
    mu_assert("POSIX keeps backslash as a filename character",
              expect_calls("C:\\dir\\leaf", 0, {"C:\\dir\\leaf"}) == 0);
#endif
    return NULL;
}
