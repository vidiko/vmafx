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
#include <iostream>
#include <string>
#include <string_view>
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
    {.path = "a", .root = "", .valid = true},     /* one-character relative (regression) */
    {.path = "ab", .root = "", .valid = true},    /* two-character relative */
    {.path = "a/b", .root = "", .valid = true},   /* nested relative */
    {.path = "a/b/c", .root = "", .valid = true}, /* deeper relative */
    {.path = "C:rel", .root = "", .valid = true}, /* drive-relative: creatable as-is */
    /* Drive roots. */
    {.path = "C:", .root = "C:", .valid = true},            /* bare drive: root alone */
    {.path = R"(C:\)", .root = R"(C:\)", .valid = true},    /* drive root with separator */
    {.path = R"(C:\dir)", .root = R"(C:\)", .valid = true}, /* boundary: component after the root */
    {.path = R"(C:\dir\leaf)", .root = R"(C:\)", .valid = true},
    {.path = R"(z:\dir)", .root = R"(z:\)", .valid = true}, /* lowercase drive letter */
    /* Plain UNC. */
    {.path = R"(\\server\share)", .root = R"(\\server\share)", .valid = true}, /* root alone */
    {.path = R"(\\server\share\)",
     .root = R"(\\server\share\)",
     .valid = true}, /* trailing separator */
    {.path = R"(\\server\share\dir)", .root = R"(\\server\share\)", .valid = true},
    {.path = "//server/share/dir",
     .root = "//server/share/",
     .valid = true},                                      /* forward-slash style */
    {.path = R"(\\)", .root = "", .valid = false},        /* no server, no share */
    {.path = R"(\\server)", .root = "", .valid = false},  /* server only */
    {.path = R"(\\server\)", .root = "", .valid = false}, /* server only, empty share */
    /* Extended-length device forms. */
    {.path = R"(\\?\C:\)", .root = R"(\\?\C:\)", .valid = true}, /* device root alone */
    {.path = R"(\\?\C:\dir)", .root = R"(\\?\C:\)", .valid = true},
    {.path = R"(\\?\C:)", .root = R"(\\?\C:)", .valid = true}, /* device root, no separator */
    {.path = R"(\\?\UNC\server\share)", .root = R"(\\?\UNC\server\share)", .valid = true},
    {.path = R"(\\?\UNC\server\share\)", .root = R"(\\?\UNC\server\share\)", .valid = true},
    {.path = R"(\\?\UNC\server\share\dir)", .root = R"(\\?\UNC\server\share\)", .valid = true},
    {.path = R"(\\?)", .root = "", .valid = false},             /* device form with no volume */
    {.path = R"(\\?\)", .root = "", .valid = false},            /* device form with no volume */
    {.path = R"(\\?\UNC)", .root = "", .valid = false},         /* no server after UNC */
    {.path = R"(\\?\UNC\)", .root = "", .valid = false},        /* no server after UNC */
    {.path = R"(\\?\UNC\server)", .root = "", .valid = false},  /* no share */
    {.path = R"(\\?\UNC\server\)", .root = "", .valid = false}, /* empty share */
};

/* Runs every root-parsing case; returns the number of failures. */
int run_root_table()
{
    int fails = 0;
    for (const RootCase &c : kRootCases) {
        const std::size_t got = vmaf_mkdirp::root_component_end(c.path);
        const std::size_t want =
            c.valid ? std::string_view(c.root).size() : vmaf_mkdirp::kInvalidRoot;
        if (got != want) {
            std::cerr << "root_component_end(" << c.path << ") = " << got << ", want " << want
                      << '\n';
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
        std::cerr << "mkdirp(" << path << ") = " << got_rc << " with " << g_mkdir_calls.size()
                  << " calls, want " << rc << " with " << want.size() << '\n';
        return 1;
    }
    return 0;
}

mu_message_t test_root_table()
{
    mu_assert("mkdirp root parser table must pass", run_root_table() == 0);
    return nullptr;
}

mu_message_t test_walk_relative()
{
    /* Regression: a one-character relative path must reach the walk. */
    mu_assert("one-character relative path creates", expect_calls("a", 0, {"a"}) == 0);
    mu_assert("drive-relative path skips the drive designator",
              expect_calls("C:rel", 0, {"C:rel"}) == 0);
    return nullptr;
}

#ifdef _WIN32
/* Only Windows splits at a backslash and has drive, device and UNC roots. */
mu_message_t test_walk_drive()
{
    mu_assert("drive path skips the drive root",
              expect_calls(R"(C:\dir\leaf)", 0, {R"(C:\dir)", R"(C:\dir\leaf)"}) == 0);
    return nullptr;
}

mu_message_t test_walk_unc()
{
    mu_assert("UNC walk starts after the share",
              expect_calls(R"(\\server\share\dir)", 0, {R"(\\server\share\dir)"}) == 0);
    mu_assert("extended-length UNC walk starts after the share",
              expect_calls(R"(\\?\UNC\server\share\dir)", 0, {R"(\\?\UNC\server\share\dir)"}) == 0);
    return nullptr;
}

mu_message_t test_walk_root_only_and_rejected()
{
    mu_assert("exact UNC share root creates nothing",
              expect_calls(R"(\\server\share)", 0, {}) == 0);
    mu_assert("incomplete UNC root is rejected", expect_calls(R"(\\server)", -1, {}) == 0);
    mu_assert("unknown device form is rejected", expect_calls(R"(\\?\foo)", -1, {}) == 0);
    return nullptr;
}
#else
mu_message_t test_walk_posix()
{
    mu_assert("nested relative path creates each prefix",
              expect_calls("a/b/c", 0, {"a", "a/b", "a/b/c"}) == 0);
    mu_assert("absolute path never creates the root", expect_calls("/a/b", 0, {"/a", "/a/b"}) == 0);
    mu_assert("a backslash is part of a name",
              expect_calls(R"(C:\dir\leaf)", 0, {R"(C:\dir\leaf)"}) == 0);
    return nullptr;
}
#endif

} // namespace

mu_message_t run_tests(void)
{
    mu_run_test(test_root_table);
    mu_run_test(test_walk_relative);
#ifdef _WIN32
    mu_run_test(test_walk_drive);
    mu_run_test(test_walk_unc);
    mu_run_test(test_walk_root_only_and_rejected);
#else
    mu_run_test(test_walk_posix);
#endif
    return nullptr;
}
