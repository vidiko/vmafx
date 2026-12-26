/**
 *
 *  Copyright 2026 Lusoris.
 *
 * SPDX-License-Identifier: EUPL-1.2
 */

/* mkdirp() through a plain UNC path (Windows only).
 *
 * The local administrative share \\localhost\<drive>$ names the temporary
 * directory of the case without a second host.  The case checks that the
 * directory exists locally and enumerates \\localhost\<drive>$\* first
 * with FindFirstFileW(). An empty enumeration also means the share
 * answered. An unavailable share, host or network, or a refusal of the
 * account, makes the executable print skip and exit 77. Other enumeration
 * errors and a failed FindClose() fail the test. Once the share answered,
 * GetFileAttributesW() on the UNC spelling of the existing directory must
 * find a directory; any lookup error below the share root fails, access
 * denied included. When it runs, mkdirp() must create <tmp>\leaf\sub through
 * the share, and the share root itself, with and without a trailing
 * separator, must return 0.  The root parser stays covered by the
 * static_asserts in mkdirp.cpp, the EINVAL cases in test_mkdirp.c and the
 * lookup counts in test_mkdirp_root_lookups.c.  Every exit after the
 * temporary directory exists removes the tree.  Its own executable keeps a
 * skip here from hiding the test_mkdirp results.
 */

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#ifdef _WIN32
#include <windows.h>
#endif

#include "mu_table.h"
#include "test.h"
#include "vmafx_mkdirp_test_util.h"

/* NOLINTBEGIN(modernize-use-nullptr): C translation unit. The fork builds C as
 * C23, where clang-tidy also proposes the `nullptr` keyword, but MSVC's
 * documented /std:clatest C23 feature set does not include `nullptr` while the
 * required Windows build compiles this TU with cl.exe. ADR-1138. */

#ifdef _WIN32
/* A plain UNC spelling of dir plus suffix in a new heap buffer, or NULL.
 * A drive-rooted temporary directory (C:\..., \\?\C:\...) maps to the local
 * administrative share \\localhost\<drive>$ and sets *local_share; an
 * already UNC directory (\\server\share..., \\?\UNC\server\share...) keeps
 * that share, so a temp directory that is itself UNC or extended-length
 * does not fail in setup. */
static char *unc_path(const char *dir, const char *suffix, int *local_share, char *drive_out)
{
    const char *rest = NULL;
    char drive = '\0';
    *local_share = 0;
    *drive_out = '\0';
    if (dir[0] != '\0' && dir[1] == ':' && mkdirp_is_separator(dir[2])) {
        drive = dir[0];
        rest = dir + 2;
        *local_share = 1;
        *drive_out = drive;
    } else if (strncmp(dir, "\\\\?\\UNC\\", 8) == 0) {
        char *out = (char *)malloc(CASE_PATH_LEN);
        if (out == NULL)
            return NULL;
        const int n = snprintf(out, CASE_PATH_LEN, "\\\\%s%s", dir + 8, suffix);
        if (n > 0 && n < CASE_PATH_LEN)
            return out;
        free(out);
        return NULL;
    } else if (strncmp(dir, "\\\\?\\", 4) == 0 && dir[4] != '\0' && dir[5] == ':' &&
               mkdirp_is_separator(dir[6])) {
        drive = dir[4];
        rest = dir + 6;
        *local_share = 1;
        *drive_out = drive;
    } else if (strncmp(dir, "\\\\", 2) == 0 && strncmp(dir, "\\\\?\\", 4) != 0) {
        char *out = (char *)malloc(CASE_PATH_LEN);
        if (out == NULL)
            return NULL;
        const int n = snprintf(out, CASE_PATH_LEN, "%s%s", dir, suffix);
        if (n > 0 && n < CASE_PATH_LEN)
            return out;
        free(out);
        return NULL;
    } else {
        return NULL;
    }
    char *out = (char *)malloc(CASE_PATH_LEN);
    if (out == NULL)
        return NULL;
    const int n = snprintf(out, CASE_PATH_LEN, "\\\\localhost\\%c$%s%s", drive, rest, suffix);
    if (n > 0 && n < CASE_PATH_LEN)
        return out;
    free(out);
    return NULL;
}

/* mkdirp() on the share root, spelled with sep after the share name, must
 * return 0: the root exists and nothing is left to create. */
static char *check_unc_root(char drive, const char *sep)
{
    char *root = unc_root(drive, sep);
    if (root == NULL)
        return "spelling the UNC share root must succeed";
    errno = 0;
    const int rc = mkdirp(root, 0770);
    const int err = errno;
    char *msg = rc == 0 ? NULL :
                          mkdirp_failure("mkdirp on an existing UNC share root must return 0", root,
                                         rc, err);
    free(root);
    return msg;
}

/* Run the UNC checks on an open tree case whose directory the share reaches:
 * NULL, or the first failure message. */
static char *check_unc_tree(const struct entry_case *c, char drive, const char *target)
{
    mu_assert_msg(check_tree_mkdirp(c, target, "mkdirp on a plain UNC path must succeed"));
    mu_assert_msg(check_unc_root(drive, ""));
    return check_unc_root(drive, "\\");
}

/* Probe the administrative share and the existing case directory below it. */
static char *probe_unc_dir(char drive, const char *probe, int *skip)
{
    static const struct unc_lookup_ops ops = {unc_find_first, unc_find_close, unc_attributes};
    *skip = 0;
    wchar_t *wdir = case_wide_path(probe);
    if (wdir == NULL)
        return "spelling the UNC case directory in UTF-16 must succeed";
    const struct unc_probe p = look_up_unc(drive, wdir, &ops);
    free(wdir);
    return unc_probe_verdict(&p, probe, skip);
}

/* The checks of the UNC case once its paths are spelled: NULL, or the first
 * failure message.  Sets mu_skipped when the share is unavailable. */
static char *run_unc_case(const struct entry_case *c, char drive, const char *probe,
                          const char *target)
{
    if (!dir_exists(c->dir))
        return "the temporary directory of the UNC case must exist locally";
    int skip = 0;
    mu_assert_msg(probe_unc_dir(drive, probe, &skip));
    if (skip) {
        mu_skipped = 1;
        return NULL;
    }
    return check_unc_tree(c, drive, target);
}

/* The checks when the temporary directory is already UNC: the path is its
 * own share, so there is no administrative-share probe to make. */
static char *run_plain_unc_case(const struct entry_case *c, const char *probe, const char *target)
{
    if (!dir_exists(c->dir))
        return "the temporary directory of the UNC case must exist locally";
    wchar_t *wdir = case_wide_path(probe);
    if (wdir == NULL)
        return "spelling the UNC case directory in UTF-16 must succeed";
    const DWORD attrs = GetFileAttributesW(wdir);
    const DWORD err = attrs == INVALID_FILE_ATTRIBUTES ? GetLastError() : ERROR_SUCCESS;
    free(wdir);
    if (attrs == INVALID_FILE_ATTRIBUTES) {
        if (unc_share_unavailable(err)) {
            mu_skipped = 1;
            return NULL;
        }
        return "the UNC temporary directory must be reachable as a directory";
    }
    if ((attrs & FILE_ATTRIBUTE_DIRECTORY) == 0)
        return "the UNC temporary directory must be a directory";
    return check_tree_mkdirp(c, target, "mkdirp on a plain UNC path must succeed");
}

static char *test_mkdirp_unc_path(void)
{
    struct entry_case c = {NULL, NULL, NULL};
    mu_assert("preparing the UNC case must succeed", open_tree_case(&c) == 0);
    int probe_local = 0;
    int target_local = 0;
    char drive = '\0';
    char *probe = unc_path(c.dir, "", &probe_local, &drive);
    char *target = unc_path(c.dir, MKDIRP_LEAF_SUB, &target_local, &drive);
    char *msg = "the temporary directory must have a drive or UNC spelling";
    if (probe != NULL && target != NULL) {
        msg = probe_local && target_local ? run_unc_case(&c, drive, probe, target) :
                                            run_plain_unc_case(&c, probe, target);
    } else if (strncmp(c.dir, "\\\\?\\Volume{", 11) == 0) {
        /* A volume-GUID temporary directory has no drive or UNC spelling;
         * the plain-UNC case cannot run, and mkdirp() rejects that root. */
        mu_skipped = 1;
        msg = NULL;
    }
    free(target);
    free(probe);
    return finish_case(close_tree_case(&c), msg, "removing the UNC tree must succeed");
}

static const MuTest unc_tests[] = {
    MU_TEST(test_mkdirp_unc_path),
};
#endif

char *run_tests(void)
{
#ifdef _WIN32
    return mu_run_table(unc_tests, MU_TABLE_LEN(unc_tests));
#else
    /* meson registers this executable on Windows only. */
    mu_skipped = 1;
    return NULL;
#endif
}

/* NOLINTEND(modernize-use-nullptr) */
