/**
 *
 *  Copyright 2026 Lusoris.
 *
 * SPDX-License-Identifier: EUPL-1.2
 */

/* Coverage push for core/src/feature/mkdirp.c (0% baseline).
 *
 * mkdirp is the recursive-mkdir helper consumed by cambi.c's heatmap
 * sidecar (cambi.c:708).  Before this test, the file had 0/35 line
 * coverage because cambi_test never exercises the
 * `heatmaps_path` option.  This test drives the public symbol
 * directly with the same four input shapes that the cambi path
 * indirectly relies on: NULL guard, single-level mkdir, idempotent
 * re-call (EEXIST), and nested-path normalization (collapses
 * consecutive '/').
 */

#include <errno.h>

/* NOLINTBEGIN(modernize-use-nullptr): C translation unit. The fork builds C as
 * C23, where clang-tidy also proposes the `nullptr` keyword, but MSVC's
 * documented /std:clatest C23 feature set does not include `nullptr` while the
 * required Windows build compiles this TU with cl.exe, and this file mirrors
 * the C spelling of the surface it exercises. ADR-1138. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#ifdef _WIN32
#include <windows.h>
#include <direct.h> /* _rmdir */
#else
#include <unistd.h>
#endif

#include "feature/mkdirp.h"
#include "test.h"

/* Portable mkdtemp replacement: MSYS2/MinGW64 in GitHub Actions does not
 * expose a usable /tmp from the MINGW64 shell.  On _WIN32 we query
 * GetTempPathA() and create a uniquely-named subdirectory with
 * CreateDirectoryA().  On POSIX we initialise the buffer with a
 * /tmp/vmaf_mkdirp_XXXXXX template and delegate to mkdtemp(3).
 * The caller passes an uninitialised char buffer + its size; the helper
 * fills it and returns a pointer to it on success (NULL on failure).
 * The caller must remove the resulting directory via rmdir / _rmdir. */
static char *portable_mkdtemp(char *tmpl, size_t tmpl_len)
{
#ifdef _WIN32
    char base[MAX_PATH];
    DWORD baselen = GetTempPathA((DWORD)sizeof(base), base);
    if (baselen == 0 || baselen >= (DWORD)sizeof(base))
        return NULL;
    int n =
        snprintf(tmpl, tmpl_len, "%svmaf_mkdirp_%lu", base, (unsigned long)GetCurrentProcessId());
    if (n <= 0 || (size_t)n >= tmpl_len)
        return NULL;
    if (!CreateDirectoryA(tmpl, NULL))
        return NULL;
    return tmpl;
#else
    int n = snprintf(tmpl, tmpl_len, "/tmp/vmaf_mkdirp_XXXXXX");
    if (n <= 0 || (size_t)n >= tmpl_len)
        return NULL;
    return mkdtemp(tmpl);
#endif
}
#define MKDTEMP(tmpl, len) portable_mkdtemp(tmpl, len)

static int remove_dir(const char *p)
{
#ifdef _WIN32
    return _rmdir(p);
#else
    return rmdir(p);
#endif
}
#define RMDIR(p) (void)remove_dir(p)

static int change_dir(const char *p)
{
#ifdef _WIN32
    return _chdir(p);
#else
    return chdir(p);
#endif
}

static char *current_dir(char *buf, size_t len)
{
#ifdef _WIN32
    return _getcwd(buf, (int)len);
#else
    return getcwd(buf, len);
#endif
}

static char *test_mkdirp_null_path(void)
{
    int rc = mkdirp(NULL, 0770);
    mu_assert("mkdirp(NULL) must return -1", rc == -1);
    return NULL;
}

static char *test_mkdirp_single_level(void)
{
    /* Use portable mkdtemp to get a unique parent the test owns. */
    char tmpl[260];
    char *parent = MKDTEMP(tmpl, sizeof(tmpl));
    mu_assert("mkdtemp must succeed", parent != NULL);

    char path[256];
    (void)snprintf(path, sizeof(path), "%s/leaf", parent);

    int rc = mkdirp(path, 0770);
    mu_assert("mkdirp single-level must succeed", rc == 0);

    /* Cleanup. */
    const int rc_rm = remove_dir(path);
    RMDIR(parent);
    mu_assert("mkdirp must actually create the directory", rc_rm == 0);
    return NULL;
}

static char *test_mkdirp_idempotent_eexist(void)
{
    char tmpl[260];
    char *parent = MKDTEMP(tmpl, sizeof(tmpl));
    mu_assert("mkdtemp must succeed", parent != NULL);

    char path[256];
    (void)snprintf(path, sizeof(path), "%s/once", parent);

    int rc = mkdirp(path, 0770);
    mu_assert("first mkdirp must succeed", rc == 0);

    /* Second call must also return success (EEXIST is treated as 0). */
    rc = mkdirp(path, 0770);
    mu_assert("re-running mkdirp on an existing path must return 0 (EEXIST)", rc == 0);

    RMDIR(path);
    RMDIR(parent);
    return NULL;
}

static char *test_mkdirp_normalize_double_slash(void)
{
    /* path_normalize must collapse consecutive slashes; verify the
     * recursive walk produces a single nested directory regardless. */
    char tmpl[260];
    char *parent = MKDTEMP(tmpl, sizeof(tmpl));
    mu_assert("mkdtemp must succeed", parent != NULL);

    char path[512];
    (void)snprintf(path, sizeof(path), "%s//a///b///c", parent);

    int rc = mkdirp(path, 0770);
    mu_assert("mkdirp with redundant '/' must succeed", rc == 0);

    char clean[512];
    (void)snprintf(clean, sizeof(clean), "%s/a/b/c", parent);

    /* Cleanup deepest-first. A 0 return from remove_dir(clean) proves mkdirp
     * created the normalized leaf, so the test needs no separate check on the
     * name. */
    char d2[512];
    char d1[512];
    (void)snprintf(d2, sizeof(d2), "%s/a/b", parent);
    (void)snprintf(d1, sizeof(d1), "%s/a", parent);
    const int rc_rm = remove_dir(clean);
    RMDIR(d2);
    RMDIR(d1);
    RMDIR(parent);
    mu_assert("mkdirp must create the normalized nested path", rc_rm == 0);
    return NULL;
}

static char *one_char_relative_case(char *tmpl, char *saved, size_t len)
{
    /* PR 3868 review: a one-character relative path must reach the creation
     * walk. The old root parser returned 1 for "no root", which the early
     * return read as a full root for a path of length 1, so mkdirp("a")
     * reported success without creating anything. */
    char *parent = MKDTEMP(tmpl, len);
    mu_assert("mkdtemp must succeed", parent != NULL);

    mu_assert("getcwd must save the current directory", current_dir(saved, len) != NULL);
    const int chdir_in = change_dir(parent);
    const int rc = chdir_in == 0 ? mkdirp("a", 0770) : -1;
    const int rm_rc = chdir_in == 0 ? remove_dir("a") : -1;
    const int chdir_back = change_dir(saved);
    mu_assert("chdir must restore the previous directory", chdir_back == 0);

    mu_assert("mkdirp of a one-character relative path must succeed", rc == 0);
    mu_assert("mkdirp must actually create the one-character directory", rm_rc == 0);
    RMDIR(parent);
    return NULL;
}

static char *test_mkdirp_one_char_relative(void)
{
    const size_t len = 260;
    char *tmpl = (char *)malloc(len);
    char *saved = (char *)malloc(len);
    char *message = "test buffers must be allocated";
    if (tmpl != NULL && saved != NULL)
        message = one_char_relative_case(tmpl, saved, len);
    free(saved);
    free(tmpl);
    return message;
}

#ifdef _WIN32
/* With the cwd at X:\, the old walk resolves X: to the root, where mkdir
 * fails with EACCES. This reproduces issue 3724 on Windows even when the
 * original cwd and the temp directory share a drive. */
static char *drive_root_cwd_case(char *parent, char *saved_cwd, char *path)
{
    mu_assert("mkdtemp must succeed", MKDTEMP(parent, MAX_PATH) != NULL);

    const char drive = parent[0];
    const int has_drive_letter = (drive >= 'A' && drive <= 'Z') || (drive >= 'a' && drive <= 'z');
    mu_assert("temp directory must have a drive letter", has_drive_letter && parent[1] == ':');

    mu_assert("_getcwd must save the current directory", _getcwd(saved_cwd, MAX_PATH) != NULL);

    const char root[] = {drive, ':', '\\', '\0'};
    const int chdir_rc = _chdir(root);
    const int n = snprintf(path, MAX_PATH, "%s\\leaf", parent);
    const int path_fits = n >= 0 && (size_t)n < MAX_PATH;
    const int rc = chdir_rc == 0 && path_fits ? mkdirp(path, 0770) : -1;
    const int restore_rc = _chdir(saved_cwd);

    mu_assert("_chdir must switch to the temp drive root", chdir_rc == 0);
    mu_assert("_chdir must restore the current directory", restore_rc == 0);
    mu_assert("leaf path must fit in the buffer", path_fits);
    mu_assert("mkdirp of an absolute path must succeed with the cwd at its drive root", rc == 0);

    const int remove_leaf_rc = _rmdir(path);
    const int remove_parent_rc = _rmdir(parent);
    mu_assert("mkdirp must actually create the directory", remove_leaf_rc == 0);
    mu_assert("test directories must be removed", remove_parent_rc == 0);
    return NULL;
}

static char *test_mkdirp_from_drive_root_cwd(void)
{
    char *parent = (char *)malloc(MAX_PATH);
    char *saved_cwd = (char *)malloc(MAX_PATH);
    char *path = (char *)malloc(MAX_PATH);
    char *message = "test buffers must be allocated";
    if (parent != NULL && saved_cwd != NULL && path != NULL)
        message = drive_root_cwd_case(parent, saved_cwd, path);
    free(path);
    free(saved_cwd);
    free(parent);
    return message;
}
static char *test_mkdirp_unc_share_root_is_success(void)
{
    /* Issue 3741: the exact "\\\\server\\share" form is a structural root.
     * It must never be passed to mkdir — not even the "\\\\server" prefix —
     * and must be treated as already existing (success). Before the fix the
     * prefix walk tried to mkdir "\\\\" and "\\\\server" and failed. */
    mu_assert(
        "mkdirp(\"\\\\\\\\server3741\\\\share\") must succeed without creating the server prefix",
        mkdirp("\\\\server3741\\share", 0770) == 0);
    /* Forward-slash spelling normalises to the same UNC root. */
    mu_assert("mkdirp(\"//server3741/share\") must succeed after normalisation",
              mkdirp("//server3741/share", 0770) == 0);
    return NULL;
}

static char *extended_length_path_case(char *base, char *name, size_t name_size, char *path,
                                       size_t path_size, char *b, char *a)
{
    /* The "\\\\?\\" extended-length form shares the UNC root logic. Use a
     * real directory under the temp root: mkdirp must create the leaf while
     * skipping the "\\\\?\X:\\" root instead of trying to mkdir it. */
    DWORD baselen = GetTempPathA((DWORD)MAX_PATH, base);
    mu_assert("GetTempPathA must succeed", baselen > 0 && baselen < (DWORD)MAX_PATH);

    /* A per-process name keeps concurrent runs from removing each other's
     * directories and a stale fixed name from masking a creation failure. */
    int m = snprintf(name, name_size, "vmaf_unc_3741_%lu", (unsigned long)GetCurrentProcessId());
    mu_assert("unique directory name must fit", m > 0 && (size_t)m < name_size);

    int n = snprintf(path, path_size, "\\\\?\\%s%s\\a\\b", base, name);
    mu_assert("extended-length path must fit", n > 0 && (size_t)n < path_size);

    mu_assert("mkdirp over \\\\?\\ root must succeed", mkdirp(path, 0770) == 0);

    /* Confirm the leaf really exists (GetFileAttributesA accepts \\\\?\\
     * paths, unlike stat). */
    DWORD attrs = GetFileAttributesA(path);
    mu_assert("the leaf directory must exist",
              attrs != INVALID_FILE_ATTRIBUTES && (attrs & FILE_ATTRIBUTE_DIRECTORY));

    /* Cleanup deepest-first; RemoveDirectoryA accepts \\\\?\\ paths. Check
     * every result so a partial cleanup cannot hide a creation failure. */
    (void)snprintf(b, path_size, "\\\\?\\%s%s\\a", base, name);
    (void)snprintf(a, path_size, "\\\\?\\%s%s", base, name);
    const int rm_leaf = RemoveDirectoryA(path) ? 0 : -1;
    const int rm_b = RemoveDirectoryA(b) ? 0 : -1;
    const int rm_a = RemoveDirectoryA(a) ? 0 : -1;
    mu_assert("the directories created by the test must be removed",
              rm_leaf == 0 && rm_b == 0 && rm_a == 0);
    return NULL;
}

static char *test_mkdirp_extended_length_path_creates(void)
{
    const size_t name_size = 64;
    const size_t path_size = MAX_PATH + name_size + 8;
    char *base = (char *)malloc(MAX_PATH);
    char *name = (char *)malloc(name_size);
    char *path = (char *)malloc(path_size);
    char *b = (char *)malloc(path_size);
    char *a = (char *)malloc(path_size);
    char *message = "test buffers must be allocated";
    if (base != NULL && name != NULL && path != NULL && b != NULL && a != NULL)
        message = extended_length_path_case(base, name, name_size, path, path_size, b, a);
    free(a);
    free(b);
    free(path);
    free(name);
    free(base);
    return message;
}
#endif

char *run_tests(void)
{
    mu_run_test(test_mkdirp_null_path);
    mu_run_test(test_mkdirp_single_level);
    mu_run_test(test_mkdirp_idempotent_eexist);
    mu_run_test(test_mkdirp_normalize_double_slash);
    mu_run_test(test_mkdirp_one_char_relative);
#ifdef _WIN32
    mu_run_test(test_mkdirp_from_drive_root_cwd);
    mu_run_test(test_mkdirp_unc_share_root_is_success);
    mu_run_test(test_mkdirp_extended_length_path_creates);
#endif
    return NULL;
}

/* NOLINTEND(modernize-use-nullptr) */
