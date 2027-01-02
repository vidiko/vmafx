/**
 *
 *  Copyright 2026 Lusoris.
 *
 * SPDX-License-Identifier: EUPL-1.2
 */

/* mkdirp() below a read-only directory (POSIX only).
 *
 * A missing prefix below a read-only directory: mkdir of the prefix fails
 * with EACCES while its lookup fails with ENOENT, so mkdirp() must report
 * EACCES, the mkdir errno, and leave both descendants absent.  A process that
 * may write a read-only directory (root, or one whose capabilities override
 * the mode) cannot run the case: an independent write probe reports that and
 * the executable prints skip and exits 77, which meson reports as SKIP.  Its
 * own executable keeps that skip from hiding the test_mkdirp results.  The
 * static_asserts on mkdirp_error() in mkdirp.cpp pin the same mapping on
 * every platform.  The fixtures live in vmafx_mkdirp_test_util.h.
 */

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/stat.h>
#include <sys/types.h>
#ifndef _WIN32
#include <unistd.h>
#endif

#include "mu_table.h"
#include "test.h"
#include "vmafx_mkdirp_test_util.h"

/* NOLINTBEGIN(modernize-use-nullptr): C translation unit. The fork builds C as
 * C23, where clang-tidy also proposes the `nullptr` keyword, but MSVC's
 * documented /std:clatest C23 feature set does not include `nullptr` while the
 * required Windows build compiles the tests with cl.exe. ADR-1138. */

#ifndef _WIN32
/* Probe whether this process can create a directory in entry, rather than
 * assuming that only root can: a process with CAP_DAC_OVERRIDE may write a
 * 0500 directory too.  mkdir needs the same write and search permissions as
 * creating the probe file this check used to open, without a raw open() call.
 * Returns NULL with *writable set when the probe settles the question, or the
 * first fixture failure message. */
static char *probe_entry_write(const char *entry, int *writable)
{
    char *probe = case_path(entry, "/.write-probe");
    if (probe == NULL)
        return "spelling the read-only write probe path must succeed";
    const int rc = mkdir(probe, 0700);
    const int mkdir_errno = errno;
    if (rc == 0) {
        const int removed = rmdir(probe);
        free(probe);
        if (removed != 0)
            return "removing the read-only write probe must succeed";
        *writable = 1;
        return NULL;
    }
    free(probe);
    if (mkdir_errno == EACCES) {
        *writable = 0;
        return NULL;
    }
    return "probing write access to the read-only entry must fail with EACCES";
}

/* The checks of the read-only case: NULL, or the first failure message.
 * Sets mu_skipped when the write probe reports that this process may write
 * the read-only directory. */
static char *run_read_only_case(const struct entry_case *c, const char *sub)
{
    if (mkdir(c->entry, 0500) != 0)
        return "creating the read-only directory must succeed";
    int writable = 0;
    char *probe_msg = probe_entry_write(c->entry, &writable);
    if (probe_msg != NULL)
        return probe_msg;
    if (!writable) {
        mu_assert_msg(check_mkdirp_errno(
            c->below, EACCES, "mkdirp below a read-only directory must fail with EACCES"));
        struct stat info;
        const int sub_status = lstat(sub, &info);
        const int sub_errno = errno;
        const int leaf_status = lstat(c->below, &info);
        const int leaf_errno = errno;
        mu_assert("the read-only case must leave both descendants absent",
                  sub_status == -1 && sub_errno == ENOENT && leaf_status == -1 &&
                      leaf_errno == ENOENT);
        return NULL;
    }
    if (fprintf(stderr, "test_mkdirp_read_only_prefix: this process may write a "
                        "read-only directory, skipping\n") < 0)
        return "the note that the read-only case was skipped could not be written to stderr";
    mu_skipped = 1;
    return NULL;
}

static char *test_mkdirp_read_only_prefix(void)
{
    struct entry_case c = {NULL, NULL, NULL};
    mu_assert("preparing the read-only case must succeed",
              open_entry_case(&c, "/entry", "/entry/sub/leaf") == 0);
    char *sub = case_path(c.dir, "/entry/sub");
    char *msg = sub != NULL ? run_read_only_case(&c, sub) :
                              "spelling the read-only case paths must succeed";
    /* The teardown also removes entry/sub/leaf and entry/sub, which only a
     * process that may write the 0500 entry (root, or one whose capabilities
     * override the mode) could have created, and that process may remove
     * them again.  The entry keeps mode 0500: removing an empty directory
     * needs write permission on its parent only. */
    const int closed = close_tree_case_with(&c, sub);
    free(sub);
    return finish_case(closed, msg, "removing the read-only case must succeed");
}

static const MuTest read_only_tests[] = {
    MU_TEST(test_mkdirp_read_only_prefix),
};
#endif

char *run_tests(void)
{
#ifndef _WIN32
    return mu_run_table(read_only_tests, MU_TABLE_LEN(read_only_tests));
#else
    /* meson registers this executable on POSIX hosts only. */
    mu_skipped = 1;
    return NULL;
#endif
}

/* NOLINTEND(modernize-use-nullptr) */
