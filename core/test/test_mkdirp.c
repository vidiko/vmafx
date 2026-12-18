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
 * directly with the input shapes that the cambi path indirectly
 * relies on: NULL guard, single-level mkdir, idempotent re-call
 * (EEXIST), and nested-path normalization (collapses consecutive
 * '/').  It also pins the errno contract for an entry that is not a
 * directory (a regular file, a symlink loop, a dangling symlink) in
 * the middle of the path, at the leaf and before a trailing
 * separator, for a real mkdir failure (an over-long name), and for the
 * errno text helper the failure messages use.  On Windows it returns 0
 * for the existing drive root, creates a tree and pins ENOTDIR below a
 * temporary directory whose UTF-8 spelling exceeds MAX_PATH, including
 * a padded base that forces an extended-length spelling, pins EINVAL
 * for a path that starts with two separators but holds no complete volume
 * root (device paths included), creates a tree through an extended-length
 * path, and pins the verdict of the UNC probe on forced share and lookup
 * results, including the descendant lookup after a denied enumeration.
 * test_mkdirp_unc.c covers the plain UNC spelling, test_mkdirp_root_lookups.c
 * the lookups a volume root takes,
 * and test_mkdirp_read_only.c the prefix below a read-only directory,
 * which it reports as skipped under root.  Every
 * case spells the paths its teardown removes before the call under test,
 * so every exit removes its tree.  The fixtures live in
 * vmafx_mkdirp_test_util.h.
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
#include <wchar.h>
#include <windows.h>
#else
#include <unistd.h>
#endif

#include "compat/crt_portable.h"
#include "compat/path_utf8.h"
#include "feature/mkdirp.h"
#include "mu_table.h"
#include "test.h"
#include "vmafx_mkdirp_test_util.h"

/* Fill the first n bytes of buf with ch. */
static void fill_bytes(char *buf, size_t n, char ch)
{
    for (size_t i = 0; i < n; ++i)
        buf[i] = ch;
}

static char *test_mkdirp_null_path(void)
{
    int rc = mkdirp(NULL, 0770);
    mu_assert("mkdirp(NULL) must return -1", rc == -1);
    return NULL;
}

static char *test_mkdirp_single_level(void)
{
    /* The case spells its leaf before the call (entry and below name the
     * same directory), so every exit removes the tree. */
    struct entry_case c = {NULL, NULL, NULL};
    mu_assert("preparing the single-level case must succeed",
              open_entry_case(&c, MKDIRP_LEAF, MKDIRP_LEAF) == 0);
    char *msg = check_tree_mkdirp(&c, c.below, "mkdirp single-level must succeed");
    return finish_case(close_tree_case(&c), msg, "removing the single-level case must succeed");
}

#ifdef _WIN32
static char *test_mkdirp_existing_drive_root(void)
{
    /* A drive root already exists, but _wmkdir("C:\\") reports EACCES rather
     * than EEXIST.  mkdirp must recognize the directory instead of trusting
     * the mkdir errno.  Use the drive that owns the Windows directory so the
     * case is deterministic without creating a temporary parent. */
    char *windir = (char *)malloc(MAX_PATH);
    if (windir == NULL)
        return "allocating the Windows directory buffer must succeed";
    UINT n = GetWindowsDirectoryA(windir, (UINT)MAX_PATH);
    if (n <= 2 || n >= (UINT)MAX_PATH || windir[1] != ':') {
        free(windir);
        return "GetWindowsDirectoryA must return a drive-rooted directory";
    }
    const char drive = windir[0];
    free(windir);

    char *root = (char *)malloc(4);
    if (root == NULL)
        return "allocating the drive-root buffer must succeed";
    root[0] = drive;
    root[1] = ':';
    root[2] = '\\';
    root[3] = '\0';
    errno = 0;
    int rc = mkdirp(root, 0770);
    char *msg = NULL;
    if (rc != 0)
        msg = mkdirp_failure("mkdirp on an existing drive root must return 0", root, rc, errno);
    free(root);
    return msg;
}

static char *test_mkdirp_from_drive_root_cwd(void)
{
    /* This is the shape reported in issue 3724: an absolute path under a
     * temporary directory while the process cwd is the drive root.  The old
     * walk created the bare `C:` prefix there, and mkdir on the root returned
     * EACCES.  The root check must start the walk after `C:\` instead. */
    struct entry_case c = {NULL, NULL, NULL};
    if (open_entry_case(&c, MKDIRP_LEAF, MKDIRP_LEAF) != 0)
        return "preparing the drive-root cwd case must succeed";
    char *msg = NULL;
    if (c.dir[1] != ':')
        msg = "the temporary directory must be drive-rooted";
    wchar_t *saved = NULL;
    DWORD saved_len = 0;
    if (msg == NULL) {
        saved_len = GetCurrentDirectoryW(0, NULL);
        if (saved_len == 0)
            msg = "measuring the current directory must succeed";
    }
    if (msg == NULL) {
        saved = (wchar_t *)malloc((size_t)saved_len * sizeof(wchar_t));
        if (saved == NULL)
            msg = "allocating the saved-directory buffer must succeed";
    }
    if (msg == NULL && GetCurrentDirectoryW(saved_len, saved) == 0)
        msg = "saving the current directory must succeed";
    const wchar_t root[] = {(wchar_t)(unsigned char)c.dir[0], L':', L'\\', L'\0'};
    int changed = 0;
    if (msg == NULL) {
        changed = SetCurrentDirectoryW(root) != 0;
        if (!changed)
            msg = "switching to the drive root must succeed";
    }
    if (msg == NULL)
        msg = check_tree_mkdirp(&c, c.entry,
                                "mkdirp of an absolute path from the drive root must succeed");
    if (changed && !SetCurrentDirectoryW(saved) && msg == NULL)
        msg = "restoring the current directory must succeed";
    free(saved);
    return finish_case(close_tree_case(&c), msg, "removing the drive-root cwd case must succeed");
}
#endif

static char *test_mkdirp_idempotent_eexist(void)
{
    struct entry_case c = {NULL, NULL, NULL};
    mu_assert("preparing the idempotence case must succeed",
              open_entry_case(&c, MKDIRP_LEAF, MKDIRP_LEAF) == 0);
    char *msg = check_tree_mkdirp(&c, c.below, "first mkdirp must succeed");
    /* A second call on the existing leaf must also return 0 (EEXIST). */
    if (msg == NULL) {
        msg = check_tree_mkdirp(&c, c.below,
                                "re-running mkdirp on an existing path must return 0 (EEXIST)");
    }
    return finish_case(close_tree_case(&c), msg, "removing the idempotence case must succeed");
}

static char *test_mkdirp_normalize_double_slash(void)
{
    /* path_normalize must collapse consecutive separators; the walk must
     * create one nested directory regardless.  Every directory the
     * teardown removes (dir/a/b/c, dir/a/b, dir/a) is spelled before the
     * call. */
    struct entry_case c = {NULL, NULL, NULL};
    mu_assert("preparing the redundant-separator case must succeed",
              open_entry_case(&c, "/a", "/a/b/c") == 0);
    char *middle = case_path(c.dir, "/a/b");
    char *target = case_path(c.dir, "//a///b///c");
    char *msg = "spelling the redundant-separator paths must succeed";
    if (middle != NULL && target != NULL)
        msg = check_tree_mkdirp(&c, target, "mkdirp with redundant '/' must succeed");
    free(target);
    const int closed = close_tree_case_with(&c, middle);
    free(middle);
    return finish_case(closed, msg, "removing the redundant-separator tree must succeed");
}

/* Remove the entry (a file or link, if the case created it) and the
 * directory of an entry case, then free its buffers.  0 when both are gone,
 * else the first teardown_failure() result.  The entry goes first, in its
 * own statement: the order in which a call evaluates its arguments is
 * unspecified, and the directory is not empty until the entry is gone. */
static int close_entry_case(struct entry_case *c)
{
    const int entry_status = teardown_remove(c->entry, 1, 1);
    const int status = teardown_merge(entry_status, teardown_remove(c->dir, 0, 0));
    free_entry_case(c);
    return status;
}

/* Close an entry case after its checks: msg, the first failed check, when
 * there is one, else cleanup_msg when the case could not be removed, else
 * NULL.  The checks report while the paths still exist. */
static char *finish_entry_case(struct entry_case *c, char *msg, const char *cleanup_msg)
{
    return finish_case(close_entry_case(c), msg, cleanup_msg);
}

#ifdef _WIN32
#define EXTENDED_PREFIX "\\\\?\\"

static int is_extended_path(const char *path)
{
    return strncmp(path, EXTENDED_PREFIX, sizeof(EXTENDED_PREFIX) - 1u) == 0;
}

/* Attach suffix to a fully qualified drive or UNC path in extended-length
 * form. Return a new heap buffer, or NULL. */
static char *extended_path(const char *dir, const char *suffix)
{
    if (is_extended_path(dir))
        return case_path(dir, suffix);
    const int unc = dir[0] == '\\' && dir[1] == '\\';
    char *out = (char *)malloc(CASE_PATH_LEN);
    if (out == NULL)
        return NULL;
    const char *prefix = unc ? "\\\\?\\UNC\\" : EXTENDED_PREFIX;
    const int n = snprintf(out, CASE_PATH_LEN, "%s%s%s", prefix, unc ? &dir[2] : dir, suffix);
    if (n > 0 && n < CASE_PATH_LEN)
        return out;
    free(out);
    return NULL;
}

static char *test_mkdirp_extended_path(void)
{
    /* The prefix walk must skip the \\?\ namespace marker and the drive root;
     * it must not call mkdir on \\? or \\?\C:.  A local extended-length path
     * reaches a real volume without needing a network share.  The teardown
     * removes the extended spelling of leaf\sub and leaf, which name the
     * same directories as the local ones the check looks up. */
    struct entry_case c = {NULL, NULL, NULL};
    mu_assert("preparing the extended-length case must succeed", open_tree_case(&c) == 0);
    char *target = extended_path(c.dir, MKDIRP_LEAF_SUB);
    char *ext_entry = extended_path(c.dir, MKDIRP_LEAF);
    char *msg = "spelling the extended-length paths must succeed";
    if (target != NULL && ext_entry != NULL) {
        msg = check_tree_mkdirp(&c, target, "mkdirp on an extended-length path must succeed");
        free(c.below);
        free(c.entry);
        c.below = target;
        c.entry = ext_entry;
        target = NULL;
        ext_entry = NULL;
    }
    free(target);
    free(ext_entry);
    return finish_case(close_tree_case(&c), msg, "removing the extended-length tree must succeed");
}

/* Paths that start with two separators but hold no complete volume root: an
 * empty or missing server or share, a bare `\\?\` prefix, an
 * extended-length prefix without a drive or UNC root, or a `\\.\` device
 * path, which mkdirp() does not support.  mkdirp() refuses each with EINVAL
 * before it looks anything up, so it creates nothing.  Before the fix `\\`
 * and `//` returned 0, the server-only forms failed with ENOENT after a
 * lookup, and `\\.\C:\child` took `\\.\C:` for a UNC share root and
 * looked it up. */
static const char *const incomplete_roots[] = {
    "\\\\",
    "//",
    "\\\\localhost",
    "\\\\localhost\\",
    "//localhost/",
    "\\\\?",
    "\\\\?\\",
    "\\\\?\\C:",
    "\\\\?\\name\\leaf",
    "\\\\?\\UNC",
    "\\\\?\\UNC\\localhost",
    "\\\\?\\UNC\\localhost\\",
    "\\\\.",
    "\\\\.\\",
    "\\\\.\\C:\\child",
    "//./C:/child",
    "\\\\.\\pipe\\vmaf_mkdirp",
};

static char *test_mkdirp_incomplete_root(void)
{
    for (size_t i = 0; i < sizeof(incomplete_roots) / sizeof(incomplete_roots[0]); ++i) {
        mu_assert_msg(check_mkdirp_errno(incomplete_roots[i], EINVAL,
                                         "mkdirp on a path without a complete volume root "
                                         "must fail with EINVAL"));
    }
    return NULL;
}

/* System error 1203 can mean an invalid path as well as no network provider. */
#define UNC_AMBIGUOUS_PATH 1203u

#define UNC_CALL_BITS 2u
enum unc_call {
    UNC_FIND = 1u,
    UNC_CLOSE = 2u,
    UNC_ATTRIBUTES = 3u,
    UNC_FIND_CLOSE = (UNC_FIND << UNC_CALL_BITS) | UNC_CLOSE,
    UNC_FIND_ATTRIBUTES = (UNC_FIND << UNC_CALL_BITS) | UNC_ATTRIBUTES,
    UNC_FIND_CLOSE_ATTRIBUTES = (UNC_FIND_CLOSE << UNC_CALL_BITS) | UNC_ATTRIBUTES,
};

struct unc_probe_case {
    DWORD find_err, close_err, attrs, attr_err;
    unsigned calls;
    int skip, fail;
};

#define UNC_SHARE_REFUSED(err, skip)                                                               \
    {(err), 0, INVALID_FILE_ATTRIBUTES, 0, UNC_FIND, (skip), !(skip)}
#define UNC_ENUM_DENIED(attrs, err, skip, fail)                                                    \
    {ERROR_ACCESS_DENIED, 0, (attrs), (err), UNC_FIND_ATTRIBUTES, (skip), (fail)}
#define UNC_BELOW_SHARE(attrs, err, fail)                                                          \
    {0, 0, (attrs), (err), UNC_FIND_CLOSE_ATTRIBUTES, 0, (fail)}

static const struct unc_probe_case unc_probe_cases[] = {
    UNC_BELOW_SHARE(FILE_ATTRIBUTE_DIRECTORY, ERROR_SUCCESS, 0),
    {ERROR_FILE_NOT_FOUND, 0, FILE_ATTRIBUTE_DIRECTORY, 0, UNC_FIND_ATTRIBUTES, 0, 0},
    {ERROR_FILE_NOT_FOUND, 0, INVALID_FILE_ATTRIBUTES, ERROR_ACCESS_DENIED, UNC_FIND_ATTRIBUTES, 0,
     1},
    UNC_SHARE_REFUSED(ERROR_NO_MORE_FILES, 0),
    {0, ERROR_ACCESS_DENIED, INVALID_FILE_ATTRIBUTES, 0, UNC_FIND_CLOSE, 0, 1},
    UNC_ENUM_DENIED(FILE_ATTRIBUTE_DIRECTORY, ERROR_SUCCESS, 0, 0),
    UNC_ENUM_DENIED(INVALID_FILE_ATTRIBUTES, ERROR_ACCESS_DENIED, 1, 0),
    UNC_ENUM_DENIED(INVALID_FILE_ATTRIBUTES, ERROR_BAD_NET_NAME, 1, 0),
    UNC_ENUM_DENIED(INVALID_FILE_ATTRIBUTES, ERROR_BAD_NETPATH, 0, 1),
    UNC_ENUM_DENIED(INVALID_FILE_ATTRIBUTES, ERROR_NETNAME_DELETED, 0, 1),
    UNC_ENUM_DENIED(INVALID_FILE_ATTRIBUTES, ERROR_NO_NETWORK, 0, 1),
    UNC_ENUM_DENIED(INVALID_FILE_ATTRIBUTES, ERROR_NETWORK_UNREACHABLE, 0, 1),
    UNC_ENUM_DENIED(INVALID_FILE_ATTRIBUTES, ERROR_HOST_UNREACHABLE, 0, 1),
    UNC_ENUM_DENIED(INVALID_FILE_ATTRIBUTES, ERROR_LOGON_FAILURE, 0, 1),
    UNC_ENUM_DENIED(INVALID_FILE_ATTRIBUTES, ERROR_FILE_NOT_FOUND, 0, 1),
    UNC_ENUM_DENIED(INVALID_FILE_ATTRIBUTES, ERROR_GEN_FAILURE, 0, 1),
    UNC_ENUM_DENIED(FILE_ATTRIBUTE_NORMAL, ERROR_SUCCESS, 0, 1),
    UNC_SHARE_REFUSED(ERROR_NETWORK_ACCESS_DENIED, 1),
    UNC_SHARE_REFUSED(ERROR_LOGON_FAILURE, 1),
    UNC_SHARE_REFUSED(ERROR_BAD_NETPATH, 1),
    UNC_SHARE_REFUSED(ERROR_BAD_NET_NAME, 1),
    UNC_SHARE_REFUSED(ERROR_NETNAME_DELETED, 1),
    UNC_SHARE_REFUSED(ERROR_NO_NETWORK, 1),
    UNC_SHARE_REFUSED(ERROR_NETWORK_UNREACHABLE, 1),
    UNC_SHARE_REFUSED(ERROR_HOST_UNREACHABLE, 1),
    UNC_SHARE_REFUSED(UNC_AMBIGUOUS_PATH, 0),
    UNC_SHARE_REFUSED(ERROR_REM_NOT_LIST, 0),
    UNC_SHARE_REFUSED(ERROR_BAD_DEV_TYPE, 0),
    UNC_SHARE_REFUSED(ERROR_INVALID_NAME, 0),
    UNC_SHARE_REFUSED(ERROR_PATH_NOT_FOUND, 0),
    UNC_SHARE_REFUSED(ERROR_DIR_NOT_ROOT, 0),
    UNC_BELOW_SHARE(INVALID_FILE_ATTRIBUTES, ERROR_ACCESS_DENIED, 1),
    UNC_BELOW_SHARE(INVALID_FILE_ATTRIBUTES, ERROR_LOGON_FAILURE, 1),
    UNC_BELOW_SHARE(INVALID_FILE_ATTRIBUTES, ERROR_BAD_NET_NAME, 1),
    UNC_BELOW_SHARE(INVALID_FILE_ATTRIBUTES, ERROR_NETNAME_DELETED, 1),
    UNC_BELOW_SHARE(INVALID_FILE_ATTRIBUTES, ERROR_NO_NETWORK, 1),
    UNC_BELOW_SHARE(INVALID_FILE_ATTRIBUTES, ERROR_NETWORK_UNREACHABLE, 1),
    UNC_BELOW_SHARE(INVALID_FILE_ATTRIBUTES, ERROR_HOST_UNREACHABLE, 1),
    UNC_BELOW_SHARE(INVALID_FILE_ATTRIBUTES, UNC_AMBIGUOUS_PATH, 1),
    UNC_BELOW_SHARE(INVALID_FILE_ATTRIBUTES, ERROR_BAD_NETPATH, 1),
    UNC_BELOW_SHARE(INVALID_FILE_ATTRIBUTES, ERROR_FILE_NOT_FOUND, 1),
    UNC_BELOW_SHARE(INVALID_FILE_ATTRIBUTES, ERROR_PATH_NOT_FOUND, 1),
    UNC_BELOW_SHARE(INVALID_FILE_ATTRIBUTES, ERROR_INVALID_NAME, 1),
    UNC_BELOW_SHARE(FILE_ATTRIBUTE_NORMAL, ERROR_SUCCESS, 1),
};

static const wchar_t *const fake_unc_dir = L"\\\\localhost\\C$\\case";

static struct unc_probe_trace {
    const struct unc_probe_case *row;
    unsigned calls;
    size_t count;
    int args_ok;
} unc_trace;

static void record_unc_call(unsigned call, int args_ok)
{
    if (unc_trace.count >= 3u) {
        unc_trace.args_ok = 0;
        return;
    }
    unc_trace.calls = (unc_trace.calls << UNC_CALL_BITS) | call;
    ++unc_trace.count;
    unc_trace.args_ok = unc_trace.args_ok && args_ok;
}

static HANDLE fake_unc_find(LPCWSTR path, LPWIN32_FIND_DATAW data)
{
    record_unc_call(UNC_FIND, wcscmp(path, L"\\\\localhost\\C$\\*") == 0 && data != NULL);
    SetLastError(unc_trace.row->find_err);
    return unc_trace.row->find_err == ERROR_SUCCESS ? &unc_trace : INVALID_HANDLE_VALUE;
}

static BOOL fake_unc_close(HANDLE handle)
{
    record_unc_call(UNC_CLOSE, handle == &unc_trace);
    SetLastError(unc_trace.row->close_err);
    return unc_trace.row->close_err == ERROR_SUCCESS;
}

static DWORD fake_unc_attributes(LPCWSTR path)
{
    record_unc_call(UNC_ATTRIBUTES, wcscmp(path, fake_unc_dir) == 0);
    SetLastError(unc_trace.row->attr_err);
    return unc_trace.row->attrs;
}

static char *test_mkdirp_unc_probe_verdict(void)
{
    static const struct unc_lookup_ops ops = {fake_unc_find, fake_unc_close, fake_unc_attributes};
    wchar_t *other_drive = unc_root_pattern('D');
    mu_assert("spelling the share pattern must succeed", other_drive != NULL);
    const int matches_drive = wcscmp(other_drive, L"\\\\localhost\\D$\\*") == 0;
    free(other_drive);
    mu_assert("the share pattern uses the requested drive", matches_drive);
    for (size_t i = 0; i < sizeof(unc_probe_cases) / sizeof(unc_probe_cases[0]); ++i) {
        const struct unc_probe_case *pc = &unc_probe_cases[i];
        unc_trace = (struct unc_probe_trace){pc, 0, 0, 1};
        const struct unc_probe probe = look_up_unc('C', fake_unc_dir, &ops);
        mu_assert("UNC enumeration, close and lookup must use the expected arguments and order",
                  unc_trace.args_ok && unc_trace.calls == pc->calls);
        int skip = -1;
        const char *msg = unc_probe_verdict(&probe, "(forced probe)", &skip);
        mu_assert("a forced UNC probe must reach its verdict",
                  skip == pc->skip && (msg != NULL) == pc->fail);
    }
    return NULL;
}
#endif

/* Create the entry of a case at path: a symbolic link to target, or a
 * regular file when target is NULL.  0 on success, -1 on failure (always -1
 * for a link on Windows, which has no POSIX symlink()). */
static int create_entry(const char *path, const char *target)
{
    if (target != NULL) {
#ifndef _WIN32
        return symlink(target, path) == 0 ? 0 : -1;
#else
        return -1;
#endif
    }
    FILE *fp = vmaf_fopen_utf8(path, "w");
    if (fp == NULL)
        return -1;
    return fclose(fp) == 0 ? 0 : -1;
}

/* Check an open regular-file or symlink case, then remove its tree. */
static char *check_open_entry(struct entry_case *c, const char *target, int expect_below,
                              const char *expect_msg)
{
    char *msg = create_entry(c->entry, target) == 0 ? NULL : "creating the entry must succeed";
    if (msg == NULL) {
        msg = check_mkdirp_errno(
            c->entry, EEXIST, "mkdirp on an entry that is not a directory must fail with EEXIST");
    }
    if (msg == NULL)
        msg = check_mkdirp_errno(c->below, expect_below, expect_msg);
    return finish_entry_case(c, msg, "removing the entry case must succeed");
}

static char *check_entry(const char *target, const char *below_suffix, int expect_below,
                         const char *expect_msg)
{
    struct entry_case c = {NULL, NULL, NULL};
    mu_assert("preparing the entry case must succeed",
              open_entry_case(&c, "/entry", below_suffix) == 0);
    return check_open_entry(&c, target, expect_below, expect_msg);
}

static char *test_mkdirp_regular_file_prefix(void)
{
    /* A regular file in the middle of the path is not a directory. */
    return check_entry(NULL, "/entry/leaf", ENOTDIR,
                       "mkdirp below a regular file must fail with ENOTDIR");
}

static char *test_mkdirp_regular_file_trailing_separator(void)
{
    /* A trailing separator belongs to the leaf: `file/` and `file//` name the
   * file itself, so mkdirp keeps EEXIST, as mkdir("file/") reports it. */
    char *msg = check_entry(NULL, "/entry/", EEXIST,
                            "mkdirp on a regular file with a trailing separator must fail "
                            "with EEXIST");
    if (msg != NULL)
        return msg;
    return check_entry(NULL, "/entry//", EEXIST,
                       "mkdirp on a regular file with two trailing separators must fail "
                       "with EEXIST");
}

#ifdef _WIN32
#define TMP_VALUE_LEN (32767u + 1u)

/* On success NULL represents a missing TMP, and L"" represents an empty TMP. */
static int save_tmp(wchar_t **saved)
{
    *saved = (wchar_t *)malloc(TMP_VALUE_LEN * sizeof(wchar_t));
    if (*saved == NULL)
        return -1;
    SetLastError(ERROR_SUCCESS);
    const DWORD n = GetEnvironmentVariableW(L"TMP", *saved, TMP_VALUE_LEN);
    const DWORD err = n == 0 ? GetLastError() : ERROR_SUCCESS;
    if (n < TMP_VALUE_LEN && err == ERROR_SUCCESS) {
        (*saved)[n] = L'\0';
        return 0;
    }
    free(*saved);
    *saved = NULL;
    return err == ERROR_ENVVAR_NOT_FOUND ? 0 : -1;
}

static int set_tmp(const wchar_t *value)
{
    if (SetEnvironmentVariableW(L"TMP", value))
        return 0;
    const DWORD err = GetLastError();
    return value == NULL && err == ERROR_ENVVAR_NOT_FOUND ? 0 : -1;
}

static int tmp_matches(const wchar_t *expected)
{
    wchar_t *value = NULL;
    const int saved = save_tmp(&value);
    const int matches =
        saved == 0 &&
        (expected != NULL ? value != NULL && wcscmp(value, expected) == 0 : value == NULL);
    free(value);
    return matches;
}

static char *check_tmp_round_trip(const wchar_t *initial)
{
    wchar_t *saved = NULL;
    if (set_tmp(initial) != 0 || save_tmp(&saved) != 0)
        return "setting and saving the fixture TMP must succeed";
    char *msg = NULL;
    if (set_tmp(L"replacement") != 0 || set_tmp(saved) != 0) {
        msg = "changing and restoring the fixture TMP must succeed";
    } else if (!tmp_matches(initial)) {
        msg = "restored TMP must match the initial value and presence";
    }
    free(saved);
    return msg;
}

static char *test_save_tmp(void)
{
    static const wchar_t *const values[] = {NULL, L"", L"original"};
    wchar_t *original = NULL;
    mu_assert("saving the original TMP must succeed", save_tmp(&original) == 0);
    char *msg = NULL;
    for (size_t i = 0; i < sizeof(values) / sizeof(values[0]) && msg == NULL; ++i)
        msg = check_tmp_round_trip(values[i]);
    const int restored = set_tmp(original);
    free(original);
    if (restored != 0) {
        if (fprintf(stderr, "restoring the original TMP failed\n") < 0 && msg == NULL)
            return "the TMP restoration failure could not be written to stderr";
        if (msg == NULL)
            return "restoring the original TMP must succeed";
    }
    return msg;
}

#define EURO_UTF8 "\xE2\x82\xAC"
#define EURO_BYTES (sizeof(EURO_UTF8) - 1u)
#define EURO_COMPONENT_MAX 40u
#define EURO_MAX_COUNT (MAX_PATH / EURO_BYTES + 1u)
#define EURO_MAX_COMPONENTS ((EURO_MAX_COUNT + EURO_COMPONENT_MAX - 1u) / EURO_COMPONENT_MAX)
#define EURO_EXPECTED_PREFIX "\\\xE2\x82\xAC\xE2\x82\xAC"
#define EURO_TREE_DIR "\\tree"
#define EURO_FILE_DIR "\\file"
#define EURO_FILE_BELOW "\\entry\\leaf"
/* The file case has the longest suffix below the Euro parent. */
#define EURO_CASE_SUFFIX_LEN (sizeof(EURO_FILE_DIR) + sizeof(EURO_FILE_BELOW) - 2u)
/* Directory creation must leave room for an 8.3 name after the deepest directory. */
#define EURO_TREE_SUFFIX_LEN (sizeof(EURO_TREE_DIR) + sizeof(MKDIRP_LEAF_SUB) - 2u)
#define EURO_MAX_DIR_UNITS (MAX_PATH - 12u)

static int advance_euro_offset(int written, size_t capacity, size_t *used)
{
    if (written < 0 || (size_t)written >= capacity - *used)
        return -1;
    *used += (size_t)written;
    return 0;
}

/* Append a separator and one component of at most 40 Euros. */
static int format_euro_component(char *out, size_t capacity, size_t count)
{
    if (capacity < 2u || count == 0u || count > EURO_COMPONENT_MAX)
        return -1;
    out[0] = '\\';
    size_t used = 1u;
    for (size_t i = 0; i < count; ++i) {
        const int written = snprintf(&out[used], capacity - used, "%s", EURO_UTF8);
        if (advance_euro_offset(written, capacity, &used) != 0)
            return -1;
    }
    return 0;
}

static int euro_path_fits(size_t base_units, size_t parent_units)
{
    return base_units < MAX_PATH && parent_units < MAX_PATH &&
           base_units + parent_units + EURO_CASE_SUFFIX_LEN < MAX_PATH;
}

static size_t euro_count_for_bytes(size_t base_bytes)
{
    return base_bytes > MAX_PATH ? 1u : (MAX_PATH - base_bytes) / EURO_BYTES + 1u;
}

static size_t euro_component_size(size_t remaining)
{
    return remaining < EURO_COMPONENT_MAX ? remaining : EURO_COMPONENT_MAX;
}

/* Zero selects the extended spelling. Count the separator of each Euro
 * component and allow for the longest unique directory name. */
static size_t euro_count_for_base(size_t base_units, size_t base_bytes)
{
    const size_t count = euro_count_for_bytes(base_bytes);
    const size_t separators = (count + EURO_COMPONENT_MAX - 1u) / EURO_COMPONENT_MAX;
    const size_t parent_units = count + separators + MKDIRP_UNIQUE_NAME_MAX;
    if (!euro_path_fits(base_units, parent_units) ||
        base_units + parent_units + EURO_TREE_SUFFIX_LEN > EURO_MAX_DIR_UNITS)
        return 0u;
    return count;
}

static int euro_components_fit(size_t remaining)
{
    for (size_t i = 0; i < EURO_MAX_COMPONENTS && remaining > 0u; ++i) {
        const size_t part = euro_component_size(remaining);
        if (part > 40u)
            return 0;
        remaining -= part;
    }
    return remaining == 0u;
}

static char *test_euro_parent_budget(void)
{
    mu_assert("a 205-unit ASCII base must select the extended fixture",
              euro_count_for_base(205u, 205u) == 0u);
    const size_t limit = EURO_MAX_DIR_UNITS - EURO_TREE_SUFFIX_LEN - MKDIRP_UNIQUE_NAME_MAX - 2u;
    mu_assert("an exact directory budget fits one Euro",
              euro_count_for_base(limit, MAX_PATH) == 1u);
    mu_assert("one unit over the directory budget selects the extended fixture",
              euro_count_for_base(limit + 1u, MAX_PATH) == 0u);
    const size_t multibyte_units = 120u;
    mu_assert("one Euro ending at MAX_PATH bytes is insufficient",
              euro_count_for_base(multibyte_units, MAX_PATH - 3u) == 2u);
    mu_assert("one Euro ending above MAX_PATH bytes is sufficient",
              euro_count_for_base(multibyte_units, MAX_PATH - 2u) == 1u);

    const size_t drive_root_len = sizeof("C:\\") - 1u;
    const size_t largest = euro_count_for_base(drive_root_len, drive_root_len);
    mu_assert("the largest budget must fit in components of at most 40 Euros",
              largest > 40u && euro_components_fit(largest));
    return NULL;
}

static char *test_euro_path_bounds(void)
{
    const size_t component = MKDIRP_UNIQUE_NAME_MAX + 2u;
    const size_t limit = MAX_PATH - component - EURO_CASE_SUFFIX_LEN;
    mu_assert("the complete fixture may use MAX_PATH minus one units",
              euro_path_fits(limit - 1u, component));
    mu_assert("the complete fixture cannot use MAX_PATH units", !euro_path_fits(limit, component));
    return NULL;
}

static char *test_euro_component_bounds(void)
{
    const size_t capacity = sizeof(EURO_EXPECTED_PREFIX);
    const size_t oversized_capacity = 2u + 41u * EURO_BYTES;
    char *prefix = (char *)malloc(oversized_capacity);
    mu_assert("allocating the Euro prefix must succeed", prefix != NULL);
    const int formatted = format_euro_component(prefix, capacity, 2u) == 0 &&
                          strcmp(prefix, EURO_EXPECTED_PREFIX) == 0;
    const int refused = formatted && format_euro_component(prefix, capacity - 1u, 2u) == -1;
    const int oversized = format_euro_component(prefix, oversized_capacity, 41u);
    free(prefix);
    mu_assert("formatting must fit the full prefix and terminator", formatted);
    mu_assert("formatting must refuse a truncated Euro write", refused);
    mu_assert("formatting must refuse a component of 41 Euros", oversized == -1);
    size_t used = 1u;
    mu_assert("a negative write result must leave the offset unchanged",
              advance_euro_offset(-1, capacity, &used) == -1 && used == 1u);
    return NULL;
}

static int open_euro_case(struct entry_case *c, const char *parent, const char *dir_suffix,
                          const char *entry_suffix, const char *below_suffix)
{
    c->dir = case_path(parent, dir_suffix);
    if (c->dir == NULL || vmaf_mkdir_utf8(c->dir, 0700) != 0) {
        free_entry_case(c);
        return -1;
    }
    return prepare_entry_case(c, entry_suffix, below_suffix);
}

static char *run_euro_cases(const char *parent)
{
    struct entry_case c = {NULL, NULL, NULL};
    mu_assert("preparing a tree case below the non-ASCII parent must succeed",
              open_euro_case(&c, parent, EURO_TREE_DIR, MKDIRP_LEAF, MKDIRP_LEAF_SUB) == 0);
    char *msg =
        check_tree_mkdirp(&c, c.below, "mkdirp below a non-ASCII temporary directory must succeed");
    mu_assert_msg(
        finish_case(close_tree_case(&c), msg, "removing the non-ASCII tree must succeed"));
    mu_assert("preparing a file case below the non-ASCII parent must succeed",
              open_euro_case(&c, parent, EURO_FILE_DIR, "\\entry", EURO_FILE_BELOW) == 0);
    return check_open_entry(&c, NULL, ENOTDIR,
                            "mkdirp below a regular file in a non-ASCII temporary directory must "
                            "fail with ENOTDIR");
}

/* Append a component within path's allocated capacity, then create it. */
static char *make_euro_component(char *path, size_t end, size_t count)
{
    /* SAFETY: end is the terminator of the last successfully formatted path. */
    if (format_euro_component(&path[end], CASE_PATH_LEN - end, count) != 0)
        return "formatting a Euro directory component must succeed";
    if (vmaf_mkdir_utf8(path, 0700) != 0)
        return "creating a Euro directory component must succeed";
    return NULL;
}

/* Build the parent below the unique directory and unwind to that directory
 * even if creating a component or running a case fails. */
static char *run_euro_components(char *path, size_t remaining)
{
    size_t ends[EURO_MAX_COMPONENTS + 1u] = {strnlen(path, CASE_PATH_LEN)};
    size_t depth = 0;
    char *msg = NULL;
    for (; depth < EURO_MAX_COMPONENTS && remaining > 0u; ++depth) {
        const size_t count = euro_component_size(remaining);
        msg = make_euro_component(path, ends[depth], count);
        if (msg != NULL)
            break;
        ends[depth + 1u] = ends[depth] + 1u + count * EURO_BYTES;
        remaining -= count;
    }

    path[ends[depth]] = '\0';
    if (msg == NULL) {
        msg = remaining == 0u && ends[depth] > MAX_PATH ?
                  run_euro_cases(path) :
                  "the complete Euro parent must exceed MAX_PATH in UTF-8 bytes";
    }
    int closed = 0;
    for (; depth > 0u; --depth) {
        closed = teardown_merge(closed, teardown_remove(path, 0, 0));
        path[ends[depth - 1u]] = '\0';
    }
    return finish_case(closed, msg, "removing the Euro directory components must succeed");
}

static char *run_euro_fixture(const char *base, size_t euro_count, size_t units, size_t bytes)
{
    if (fprintf(stderr, "non-ASCII fixture: %s (base %zu UTF-16 units, %zu UTF-8 bytes)\n",
                is_extended_path(base) ? "extended-length" : "ordinary", units, bytes) < 0)
        return "the non-ASCII fixture path lengths could not be written to stderr";
    char *parent = (char *)malloc(CASE_PATH_LEN);
    char *other = (char *)malloc(CASE_PATH_LEN);
    if (parent == NULL || other == NULL) {
        free(other);
        free(parent);
        return "allocating the non-ASCII parents must succeed";
    }
    char *msg = "creating the unique fixture directory must succeed";
    if (windows_mkdtemp(parent, CASE_PATH_LEN, base) != NULL) {
        msg = "creating the second unique fixture directory must succeed";
        if (windows_mkdtemp(other, CASE_PATH_LEN, base) != NULL) {
            if (strcmp(parent, other) != 0) {
                msg = finish_case(teardown_remove(other, 0, 0), NULL,
                                  "removing the second unique directory must succeed");
            } else {
                msg = "two fixture directories must have different names";
            }
        }
        if (msg == NULL) {
            msg = strncmp(parent, base, strnlen(base, CASE_PATH_LEN)) == 0 ?
                      run_euro_components(parent, euro_count) :
                      "the unique fixture directory must be under the temporary base";
        }
        msg = finish_case(teardown_remove(parent, 0, 0), msg,
                          "removing the unique fixture directory must succeed");
    }
    free(other);
    free(parent);
    return msg;
}

/* Length of the temporary base in UTF-16 units, or zero on conversion failure. */
static size_t euro_base_units(const char *base)
{
    wchar_t *wide = case_wide_path(base);
    if (wide == NULL)
        return 0u;
    const size_t units = wcsnlen(wide, CASE_PATH_LEN);
    free(wide);
    return units;
}

struct euro_fixture_plan {
    const char *spelling;
    char *fallback;
    size_t euro_count;
    size_t base_units;
    size_t base_bytes;
};

/* No filesystem calls. On success, spelling borrows temp_base or points to
 * the owned fallback, which the caller frees. Lengths describe temp_base. */
static char *plan_euro_fixture(const char *temp_base, struct euro_fixture_plan *plan)
{
    const size_t units = euro_base_units(temp_base);
    if (units == 0u)
        return "the temporary base must have a valid UTF-16 spelling";
    const size_t bytes = strnlen(temp_base, CASE_PATH_LEN);
    const size_t count = euro_count_for_base(units, bytes);
    *plan = (struct euro_fixture_plan){temp_base, NULL, count, units, bytes};
    if (count != 0u)
        return NULL;

    plan->fallback = extended_path(temp_base, "");
    if (plan->fallback == NULL)
        return "spelling the extended-length temporary base must succeed";
    plan->spelling = plan->fallback;
    plan->euro_count = euro_count_for_bytes(bytes);
    return NULL;
}

typedef char *(*euro_fixture_runner)(void *context, const char *base, size_t euro_count,
                                     size_t units, size_t bytes);

static char *run_euro_filesystem_fixture(void *context, const char *base, size_t euro_count,
                                         size_t units, size_t bytes)
{
    (void)context;
    return run_euro_fixture(base, euro_count, units, bytes);
}

static char *run_euro_fixture_at_base(const char *temp_base, int require_extended,
                                      euro_fixture_runner runner, void *context)
{
    struct euro_fixture_plan plan;
    mu_assert_msg(plan_euro_fixture(temp_base, &plan));
    if (require_extended && plan.fallback == NULL)
        return "the padded base must exhaust the ordinary budget";

    char *msg = "the fallback must use the extended-length prefix";
    if (plan.fallback == NULL || is_extended_path(plan.spelling))
        msg = runner(context, plan.spelling, plan.euro_count, plan.base_units, plan.base_bytes);
    free(plan.fallback);
    return msg;
}

/* Leave room for the unique tail in the padding directory name. Its prefix
 * alone is too long to fit another unique name and a Euro tree below it. */
static char *make_euro_padding(const char *base, char *out)
{
    const size_t units = euro_base_units(base);
    if (units == 0u)
        return "the temporary base must have a valid UTF-16 spelling";
    const size_t pad_to = EURO_MAX_DIR_UNITS - MKDIRP_UNIQUE_NAME_MAX;
    char *prefix = units > pad_to ? extended_path(base, "") : case_path(base, "");
    if (prefix == NULL)
        return "spelling the padding prefix must succeed";
    const size_t pad = units < pad_to ? pad_to - units : 0u;
    const size_t bytes = strnlen(prefix, CASE_PATH_LEN);
    char *msg = "the padding prefix must fit the fixture buffer";
    if (bytes + pad < CASE_PATH_LEN) {
        fill_bytes(&prefix[bytes], pad, 'p');
        prefix[bytes + pad] = '\0';
        msg = windows_mkdtemp(out, CASE_PATH_LEN, prefix) != NULL ?
                  NULL :
                  "creating the ASCII padding directory must succeed";
    }
    free(prefix);
    return msg;
}

static char *test_mkdirp_non_ascii_parent(void)
{
    char *base = temp_base_utf8();
    mu_assert("reading the temporary directory must succeed", base != NULL);
    char *msg = run_euro_fixture_at_base(base, 0, run_euro_filesystem_fixture, NULL);
    free(base);
    return msg;
}

static char *test_mkdirp_non_ascii_extended_parent(void)
{
    char *base = temp_base_utf8();
    mu_assert("reading the temporary directory must succeed", base != NULL);
    char *padding = (char *)malloc(CASE_PATH_LEN);
    char *msg = padding != NULL ? make_euro_padding(base, padding) :
                                  "allocating the ASCII padding directory must succeed";
    free(base);
    if (msg == NULL) {
        char *padded_base = case_path(padding, "\\");
        msg = padded_base != NULL ?
                  run_euro_fixture_at_base(padded_base, 1, run_euro_filesystem_fixture, NULL) :
                  "spelling the padded base must succeed";
        free(padded_base);
        msg = finish_case(teardown_remove(padding, 0, 0), msg,
                          "removing the ASCII padding directory must succeed");
    }
    free(padding);
    return msg;
}

static char *test_euro_extended_spelling(void)
{
    static const struct {
        const char *base;
        const char *expected;
    } cases[] = {
        {"C:\\temp\\", "\\\\?\\C:\\temp\\leaf"},
        {"\\\\server\\share\\temp\\", "\\\\?\\UNC\\server\\share\\temp\\leaf"},
        {"\\\\?\\C:\\temp\\", "\\\\?\\C:\\temp\\leaf"},
        {"\\\\?\\UNC\\server\\share\\temp\\", "\\\\?\\UNC\\server\\share\\temp\\leaf"},
    };
    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); ++i) {
        char *path = extended_path(cases[i].base, "leaf");
        const int matches = path != NULL && strcmp(path, cases[i].expected) == 0;
        free(path);
        mu_assert("the extended spelling must preserve the drive or UNC base", matches);
    }
    return NULL;
}

static char *check_euro_fixture_plan(const char *base, size_t base_len, const char *prefix,
                                     size_t replaced)
{
    struct euro_fixture_plan plan;
    mu_assert_msg(plan_euro_fixture(base, &plan));
    const size_t prefix_len = strnlen(prefix, CASE_PATH_LEN);
    const int used_fallback = plan.fallback != NULL;
    /* SAFETY: the prefix match establishes the spelling offset. The rows
     * replace zero bytes or the two leading backslashes of a UNC base. */
    const int matches = strncmp(plan.spelling, prefix, prefix_len) == 0 &&
                        strcmp(&plan.spelling[prefix_len], &base[replaced]) == 0;
    /* The original base plus Euro bytes alone must exceed MAX_PATH. */
    const int enough_euros = plan.euro_count > (MAX_PATH - base_len) / EURO_BYTES;
    free(plan.fallback);
    mu_assert("the Euro fixture must select the expected budget branch",
              used_fallback == (prefix_len != 0u));
    mu_assert("the Euro fixture must preserve the base under the expected prefix", matches);
    mu_assert("the chosen Euro count must take the parent above MAX_PATH bytes", enough_euros);
    mu_assert("the plan must report the original ASCII base lengths",
              plan.base_units == base_len && plan.base_bytes == base_len);
    return NULL;
}

static char *test_euro_fixture_plan(void)
{
    static const struct {
        const char *base;
        const char *prefix;
        size_t replaced;
    } cases[] = {
        {"C:\\temp\\", "", 0u},
        {"\\\\server\\share\\temp\\", "", 0u},
        {"C:\\temp\\", EXTENDED_PREFIX, 0u},
        {"\\\\server\\share\\temp\\", "\\\\?\\UNC\\", 2u},
        {EXTENDED_PREFIX "C:\\temp\\", "", 0u},
    };
    const size_t padded_len = 230u;
    for (size_t i = 0; i < sizeof(cases) / sizeof(cases[0]); ++i) {
        char *base = case_path(cases[i].base, "");
        mu_assert("allocating the Euro plan base must succeed", base != NULL);
        size_t len = strnlen(base, CASE_PATH_LEN);
        if (cases[i].prefix[0] != '\0') {
            /* SAFETY: these ASCII literals are shorter than padded_len,
             * which leaves space for a separator and NUL in CASE_PATH_LEN. */
            fill_bytes(&base[len], padded_len - len - 1u, 'p');
            base[padded_len - 1u] = '\\';
            base[padded_len] = '\0';
            len = padded_len;
        }
        char *msg = check_euro_fixture_plan(base, len, cases[i].prefix, cases[i].replaced);
        free(base);
        mu_assert_msg(msg);
    }
    return NULL;
}

struct euro_fixture_call {
    const char *expected_prefix;
    const char *expected_suffix;
    char *message;
    size_t calls;
    size_t euro_count;
    size_t units;
    size_t bytes;
    int spelling_matches;
};

static char *record_euro_fixture_call(void *context, const char *base, size_t euro_count,
                                      size_t units, size_t bytes)
{
    struct euro_fixture_call *call = context;
    const size_t prefix_len = strnlen(call->expected_prefix, CASE_PATH_LEN);
    ++call->calls;
    /* SAFETY: the prefix match establishes the spelling offset. */
    call->spelling_matches = strncmp(base, call->expected_prefix, prefix_len) == 0 &&
                             strcmp(&base[prefix_len], call->expected_suffix) == 0;
    call->euro_count = euro_count;
    call->units = units;
    call->bytes = bytes;
    return call->message;
}

static char *check_euro_fixture_call(const char *base, int require_extended,
                                     struct euro_fixture_call *call)
{
    struct euro_fixture_plan plan;
    mu_assert_msg(plan_euro_fixture(base, &plan));
    free(plan.fallback);
    const size_t base_len = strnlen(base, CASE_PATH_LEN);
    char *msg = run_euro_fixture_at_base(base, require_extended, record_euro_fixture_call, call);
    mu_assert("the Euro fixture runner must be called once", call->calls == 1u);
    mu_assert("the runner must receive the expected UNC spelling", call->spelling_matches);
    mu_assert("the runner must receive the planned Euro count",
              call->euro_count == plan.euro_count);
    mu_assert("the runner must receive the original ASCII base lengths",
              call->units == base_len && call->bytes == base_len);
    mu_assert("the caller must return the runner's message unchanged", msg == call->message);
    return NULL;
}

static char *test_euro_fixture_runner(void)
{
    const char *short_base = "\\\\server\\share\\temp\\";
    struct euro_fixture_call ordinary = {.expected_prefix = "", .expected_suffix = short_base};
    mu_assert_msg(check_euro_fixture_call(short_base, 0, &ordinary));

    struct euro_fixture_call rejected = {.expected_prefix = "", .expected_suffix = short_base};
    char *msg = run_euro_fixture_at_base(short_base, 1, record_euro_fixture_call, &rejected);
    mu_assert("the runner must not be called when the ordinary budget suffices",
              rejected.calls == 0u);
    mu_assert("requiring an extended spelling must reject a short base",
              msg != NULL && strcmp(msg, "the padded base must exhaust the ordinary budget") == 0);

    char runner_message[] = "Euro fixture runner failure";
    struct euro_fixture_call forwarded = {
        .expected_prefix = "", .expected_suffix = short_base, .message = runner_message};
    mu_assert_msg(check_euro_fixture_call(short_base, 0, &forwarded));

    const size_t padded_len = 230u;
    char *base = case_path(short_base, "");
    mu_assert("allocating the padded UNC base must succeed", base != NULL);
    const size_t len = strnlen(base, CASE_PATH_LEN);
    /* SAFETY: short_base is an ASCII literal shorter than padded_len,
     * which leaves space for a separator and NUL in CASE_PATH_LEN. */
    fill_bytes(&base[len], padded_len - len - 1u, 'p');
    base[padded_len - 1u] = '\\';
    base[padded_len] = '\0';
    /* SAFETY: skip the two leading backslashes of the UNC base. */
    struct euro_fixture_call extended = {.expected_prefix = "\\\\?\\UNC\\",
                                         .expected_suffix = &base[2]};
    msg = check_euro_fixture_call(base, 1, &extended);
    free(base);
    return msg;
}
#endif

#ifndef _WIN32
/* The link cases run on POSIX only: creating a symbolic link on Windows needs
 * SeCreateSymbolicLinkPrivilege or developer mode, which CI runners do not
 * grant; the static_asserts on mkdirp_error() in mkdirp.cpp pin the same
 * errno mapping on every platform.  A link in the middle of the path that
 * does not resolve to a directory reports the errno of the failed lookup
 * (what mkdir on the next component reports). */
static char *test_mkdirp_symlink_loop_prefix(void)
{
    /* The link names itself, so every lookup through it fails with ELOOP. */
    return check_entry("entry", "/entry/leaf", ELOOP,
                       "mkdirp below a symlink loop must fail with ELOOP");
}

static char *test_mkdirp_dangling_symlink_prefix(void)
{
    return check_entry("missing", "/entry/leaf", ENOENT,
                       "mkdirp below a dangling symlink must fail with ENOENT");
}

static char *test_mkdirp_dangling_symlink_trailing_separator(void)
{
    /* `link/` names the link itself, as mkdir("link/") reports it. */
    char *msg = check_entry("missing", "/entry/", EEXIST,
                            "mkdirp on a dangling symlink with a trailing separator must fail "
                            "with EEXIST");
    if (msg != NULL)
        return msg;
    return check_entry("missing", "/entry//", EEXIST,
                       "mkdirp on a dangling symlink with two trailing separators must fail "
                       "with EEXIST");
}

#define LONG_NAME_LEN 300

static char *test_mkdirp_name_too_long(void)
{
    /* A component longer than NAME_MAX (255 on Linux and macOS) makes mkdir
   * fail with ENAMETOOLONG and leaves the prefix missing.  The lookup of
   * that prefix fails with ENAMETOOLONG too, so this case pins the errno
   * for over-long names only; test_mkdirp_read_only.c tells the mkdir errno
   * from the lookup errno.  Unlike a permission error, root cannot
   * bypass it. */
    char *suffix = (char *)malloc(LONG_NAME_LEN + 7);
    mu_assert("allocating the long-name suffix must succeed", suffix != NULL);
    /* "/", LONG_NAME_LEN times 'a', then the leaf "/aaaa". */
    fill_bytes(suffix, LONG_NAME_LEN + 6, 'a');
    suffix[0] = '/';
    suffix[1 + LONG_NAME_LEN] = '/';
    suffix[LONG_NAME_LEN + 6] = '\0';
    struct entry_case c = {NULL, NULL, NULL};
    const int opened = open_entry_case(&c, "/entry", suffix);
    free(suffix);
    mu_assert("preparing the long-name case must succeed", opened == 0);

    char *msg = check_mkdirp_errno(
        c.below, ENAMETOOLONG, "mkdirp through an over-long component must fail with ENAMETOOLONG");
    return finish_entry_case(&c, msg, "removing the long-name case must succeed");
}
#endif

static char *test_strerror_portable_no_buffer(void)
{
    /* Without a buffer the helper must return its fallback and write
   * nothing. */
    char *buf = (char *)malloc(8);
    mu_assert("allocating the errno text buffer must succeed", buf != NULL);
    fill_bytes(buf, 8, 'x');
    const char *no_buf = vmaf_strerror_portable(EINVAL, NULL, 8);
    const char *zero_len = vmaf_strerror_portable(EINVAL, buf, 0);
    int untouched = 1;
    for (size_t i = 0; i < 8; ++i) {
        untouched &= buf[i] == 'x';
    }
    free(buf);

    mu_assert("a NULL buffer must give the fallback text", strcmp(no_buf, "unknown error") == 0);
    mu_assert("a zero-length buffer must give the fallback text",
              strcmp(zero_len, "unknown error") == 0);
    mu_assert("a zero-length buffer must stay untouched", untouched);
    return NULL;
}

static char *check_strerror_cut(const char *full, char *cut)
{
    fill_bytes(cut, 8, 'x');
    const char *short_text = vmaf_strerror_portable(ENOENT, cut, 4);
    const int cut_ok = short_text == cut && strncmp(cut, full, 3) == 0 && cut[3] == '\0';
#if defined(_MSC_VER)
    const int fallback_ok = strcmp(short_text, "unknown error") == 0;
#else
    const int fallback_ok = 0;
#endif
    const int tail_untouched = memcmp(cut + 4, "xxxx", 4) == 0;
    mu_assert("a short buffer must receive a NUL-terminated cut of the errno text",
              cut_ok || fallback_ok);
    mu_assert("a short buffer must not be written past its length", tail_untouched);
    return NULL;
}

static char *test_strerror_portable_text_and_cut(void)
{
    /* A large buffer receives the errno text; a four-byte buffer receives
   * the first three bytes of that text and a NUL, and nothing past its
   * length.  strerror_s documents the cut but not its return value, so
   * under MSVC the fallback text also passes. */
    char *full = (char *)malloc(MKDIRP_ERRTEXT_LEN);
    mu_assert("allocating the errno text buffer must succeed", full != NULL);
    char *cut = (char *)malloc(8);
    if (cut == NULL) {
        free(full);
        return "allocating the short errno text buffer must succeed";
    }
    const char *text = vmaf_strerror_portable(ENOENT, full, MKDIRP_ERRTEXT_LEN);
    char *msg = text == full && full[0] != '\0' ? check_strerror_cut(full, cut) :
                                                  "a large buffer must receive the errno text";
    free(cut);
    free(full);
    return msg;
}

/* Tables keep run_tests() within the tidy branch threshold (mu_table.h). */
static const MuTest common_tests[] = {
    MU_TEST(test_mkdirp_null_path),
    MU_TEST(test_mkdirp_single_level),
    MU_TEST(test_mkdirp_idempotent_eexist),
    MU_TEST(test_mkdirp_normalize_double_slash),
    MU_TEST(test_mkdirp_regular_file_prefix),
    MU_TEST(test_mkdirp_regular_file_trailing_separator),
    MU_TEST(test_strerror_portable_no_buffer),
    MU_TEST(test_strerror_portable_text_and_cut),
};

#ifdef _WIN32
/* The drive-root, volume-root and TMP cases need the Windows path syntax
 * and environment. */
static const MuTest windows_tests[] = {
    MU_TEST(test_mkdirp_existing_drive_root),
    MU_TEST(test_mkdirp_from_drive_root_cwd),
    MU_TEST(test_mkdirp_non_ascii_parent),
    MU_TEST(test_mkdirp_non_ascii_extended_parent),
    MU_TEST(test_euro_path_bounds),
    MU_TEST(test_euro_component_bounds),
    MU_TEST(test_save_tmp),
    MU_TEST(test_mkdirp_extended_path),
    MU_TEST(test_mkdirp_incomplete_root),
    MU_TEST(test_mkdirp_unc_probe_verdict),
    MU_TEST(test_euro_parent_budget),
    MU_TEST(test_euro_extended_spelling),
    MU_TEST(test_euro_fixture_plan),
    MU_TEST(test_euro_fixture_runner),
};
#else
/* The link cases need POSIX symlink(); the long-name case needs NAME_MAX.
 * The read-only case lives in test_mkdirp_read_only.c, so its skip under
 * root does not hide these results. */
static const MuTest posix_tests[] = {
    MU_TEST(test_mkdirp_symlink_loop_prefix),
    MU_TEST(test_mkdirp_dangling_symlink_prefix),
    MU_TEST(test_mkdirp_dangling_symlink_trailing_separator),
    MU_TEST(test_mkdirp_name_too_long),
};
#endif

/* Run the mkdirp tests and return the first failure message, or NULL on
 * success. */
char *run_tests(void)
{
    char *msg = mu_run_table(common_tests, MU_TABLE_LEN(common_tests));
    if (msg)
        return msg;
#ifdef _WIN32
    return mu_run_table(windows_tests, MU_TABLE_LEN(windows_tests));
#else
    return mu_run_table(posix_tests, MU_TABLE_LEN(posix_tests));
#endif
}

/* NOLINTEND(modernize-use-nullptr) */
