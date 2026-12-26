/**
 *
 *  Copyright 2026 Lusoris.
 *
 * SPDX-License-Identifier: EUPL-1.2
 */

/* mkdirp() volume roots over a fake filesystem (Windows only).
 *
 * This executable links mkdirp.cpp without path_utf8.c: the two calls
 * mkdirp() makes, vmaf_path_info_utf8() and vmaf_mkdir_utf8(), are defined
 * below over a fixed table that holds at most the volume root of the case
 * and the directories mkdirp() creates, and they count their calls.  Each
 * case pins the result, the errno, the number of lookups and creates, the
 * spelling of the first lookup and, when a leaf is created, the spelling of
 * the last lookup and of the create:
 *   - a root-only path (`C:\`, `\\server\share`, `\\server\share\`, a
 *     share spelled with a doubled separator, `\\?\C:\`, `\\?\UNC\...`)
 *     looks up its root once and creates nothing;
 *   - a missing root fails with ENOENT, and a root that is a file with
 *     ENOTDIR, after that one lookup;
 *   - a missing leaf below an existing root takes a second lookup and one
 *     create, both on the leaf;
 *   - a leaf spelled with a trailing separator takes the same two lookups and
 *     one create, not a second visit at the end of the string;
 *   - when mkdir reports EACCES but the leaf exists at the second lookup, the
 *     walk accepts it: three lookups, one create and success;
 *   - an incomplete root (`\\`, `\\server\`, `\\?\C:`) or a device path
 *     (`\\.`, `\\.\`, `\\.\C:\child`, `\\.\pipe\name`) fails with EINVAL
 *     before any lookup.
 * The real filesystem never sees these paths, so `\\server\share` needs no
 * network and no case can skip.
 */

#include <errno.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "compat/path_utf8.h"
#include "feature/mkdirp.h"
#include "mu_table.h"
#include "test.h"

/* NOLINTBEGIN(modernize-use-nullptr): C translation unit. The fork builds C as
 * C23, where clang-tidy also proposes the `nullptr` keyword, but MSVC's
 * documented /std:clatest C23 feature set does not include `nullptr` while the
 * required Windows build compiles this TU with cl.exe. ADR-1138. */

#define FAKE_PATH_LEN 64
#define FAKE_ENTRIES 4

enum fake_kind { FAKE_NONE, FAKE_DIR, FAKE_FILE };

/* Paths live on the heap: the flawfinder-new gate refuses new fixed-size
 * char arrays. */
struct fake_entry {
    char *path;
    enum fake_kind kind;
};

/* The fake filesystem and the calls mkdirp() made on it. */
static struct fake_fs {
    struct fake_entry entries[FAKE_ENTRIES];
    int count;
    int lookups;
    int creates;
    char *first_lookup;
    char *last_lookup;
    char *last_create;
    char *eacces_once; /* the path mkdir refuses once with EACCES, or NULL */
} fake;

/* A copy of src in a new FAKE_PATH_LEN heap buffer, or NULL when it does not
 * fit or the allocation fails. */
static char *fake_copy(const char *src)
{
    char *dst = (char *)malloc(FAKE_PATH_LEN);
    if (dst == NULL)
        return NULL;
    const int n = snprintf(dst, FAKE_PATH_LEN, "%s", src);
    if (n >= 0 && n < FAKE_PATH_LEN)
        return dst;
    free(dst);
    return NULL;
}

/* Free every path the fake filesystem holds and zero it. */
static void fake_clear(void)
{
    for (int i = 0; i < fake.count; i++)
        free(fake.entries[i].path);
    free(fake.first_lookup);
    free(fake.last_lookup);
    free(fake.last_create);
    free(fake.eacces_once);
    fake = (struct fake_fs){0};
}

/* Replace *slot with a copy of path: 0, or -1 when the copy fails. */
static int fake_note(char **slot, const char *path)
{
    free(*slot);
    *slot = fake_copy(path);
    return *slot != NULL ? 0 : -1;
}

/* The entry spelled exactly path, or NULL. */
static const struct fake_entry *fake_find(const char *path)
{
    for (int i = 0; i < fake.count; i++) {
        if (strcmp(fake.entries[i].path, path) == 0)
            return &fake.entries[i];
    }
    return NULL;
}

/* Add path as kind: 0, or -1 when the table is full or the path too long. */
static int fake_add(const char *path, enum fake_kind kind)
{
    if (fake.count >= FAKE_ENTRIES)
        return -1;
    char *copy = fake_copy(path);
    if (copy == NULL)
        return -1;
    fake.entries[fake.count].path = copy;
    fake.entries[fake.count].kind = kind;
    fake.count++;
    return 0;
}

int vmaf_path_info_utf8(const char *path, VmafPathInfo *info)
{
    const int first = fake.lookups++ == 0;
    if ((first && fake_note(&fake.first_lookup, path) != 0) ||
        fake_note(&fake.last_lookup, path) != 0) {
        errno = ENAMETOOLONG;
        return -1;
    }
    const struct fake_entry *entry = fake_find(path);
    if (entry == NULL) {
        errno = ENOENT;
        return -1;
    }
    info->size = 0;
    info->is_regular = entry->kind == FAKE_FILE;
    info->is_directory = entry->kind == FAKE_DIR;
    return 0;
}

int vmaf_mkdir_utf8(const char *path, mode_t mode)
{
    (void)mode;
    fake.creates++;
    if (fake_note(&fake.last_create, path) != 0) {
        errno = ENAMETOOLONG;
        return -1;
    }
    /* The planted race: another process creates the directory between the
     * first lookup and mkdir, and mkdir reports EACCES instead of EEXIST. */
    if (fake.eacces_once != NULL && strcmp(fake.eacces_once, path) == 0) {
        free(fake.eacces_once);
        fake.eacces_once = NULL;
        if (fake_add(path, FAKE_DIR) != 0) {
            errno = ENOSPC;
            return -1;
        }
        errno = EACCES;
        return -1;
    }
    if (fake_find(path) != NULL) {
        errno = EEXIST;
        return -1;
    }
    if (fake_add(path, FAKE_DIR) != 0) {
        errno = ENOSPC;
        return -1;
    }
    return 0;
}

#ifdef _WIN32
/* Empty the table and the counters, hold root as kind unless kind is
 * FAKE_NONE, and plant an EACCES-once path when eacces is not NULL:
 * 0, or -1 when a path does not fit. */
static int fake_reset(const char *root, enum fake_kind kind, const char *eacces)
{
    fake_clear();
    if (eacces != NULL) {
        fake.eacces_once = fake_copy(eacces);
        if (fake.eacces_once == NULL)
            return -1;
    }
    return kind == FAKE_NONE ? 0 : fake_add(root, kind);
}

struct lookup_case {
    const char *path;    /* the mkdirp() argument */
    const char *root;    /* the root entry and the spelling of the first lookup */
    enum fake_kind kind; /* what the fake filesystem holds at root */
    int rc;
    int err; /* errno when rc is -1 */
    int lookups;
    int creates;
    const char *made;   /* the last lookup and the create, or NULL without a create */
    const char *eacces; /* mkdir refuses this path once with EACCES, then it exists */
};

static const struct lookup_case lookup_cases[] = {
    /* path, root, kind, rc, errno, lookups, creates, made, eacces */
    {"C:\\", "C:\\", FAKE_DIR, 0, 0, 1, 0, NULL, NULL},
    {"C:/", "C:\\", FAKE_DIR, 0, 0, 1, 0, NULL, NULL},
    {"C:\\", "C:\\", FAKE_NONE, -1, ENOENT, 1, 0, NULL, NULL},
    {"C:\\leaf", "C:\\", FAKE_NONE, -1, ENOENT, 1, 0, NULL, NULL},
    {"C:\\", "C:\\", FAKE_FILE, -1, ENOTDIR, 1, 0, NULL, NULL},
    {"C:\\leaf", "C:\\", FAKE_DIR, 0, 0, 2, 1, "C:\\leaf", NULL},
    {"C:\\leaf\\", "C:\\", FAKE_DIR, 0, 0, 2, 1, "C:\\leaf", NULL},
    {"C:\\retry", "C:\\", FAKE_DIR, 0, 0, 3, 1, "C:\\retry", "C:\\retry"},
    {"\\\\server\\share", "\\\\server\\share", FAKE_DIR, 0, 0, 1, 0, NULL, NULL},
    {"\\\\server\\share\\", "\\\\server\\share", FAKE_DIR, 0, 0, 1, 0, NULL, NULL},
    {"\\\\server\\\\share", "\\\\server\\share", FAKE_DIR, 0, 0, 1, 0, NULL, NULL},
    {"//server/share/", "\\\\server\\share", FAKE_DIR, 0, 0, 1, 0, NULL, NULL},
    {"\\\\server\\share", "\\\\server\\share", FAKE_NONE, -1, ENOENT, 1, 0, NULL, NULL},
    {"\\\\server\\share\\leaf", "\\\\server\\share", FAKE_FILE, -1, ENOTDIR, 1, 0, NULL, NULL},
    {"\\\\server\\share\\leaf", "\\\\server\\share", FAKE_DIR, 0, 0, 2, 1,
     "\\\\server\\share\\leaf", NULL},
    {"\\\\.name\\share", "\\\\.name\\share", FAKE_DIR, 0, 0, 1, 0, NULL, NULL},
    {"\\\\?\\C:\\", "\\\\?\\C:\\", FAKE_DIR, 0, 0, 1, 0, NULL, NULL},
    {"\\\\?\\UNC\\server\\share", "\\\\?\\UNC\\server\\share", FAKE_DIR, 0, 0, 1, 0, NULL, NULL},
    {"\\\\?\\UNC\\server\\share\\leaf", "\\\\?\\UNC\\server\\share", FAKE_DIR, 0, 0, 2, 1,
     "\\\\?\\UNC\\server\\share\\leaf", NULL},
    {"\\\\", "", FAKE_NONE, -1, EINVAL, 0, 0, NULL, NULL},
    {"\\\\\\", "", FAKE_NONE, -1, EINVAL, 0, 0, NULL, NULL},
    {"\\\\server", "", FAKE_NONE, -1, EINVAL, 0, 0, NULL, NULL},
    {"\\\\server\\", "", FAKE_NONE, -1, EINVAL, 0, 0, NULL, NULL},
    {"\\\\server\\\\", "", FAKE_NONE, -1, EINVAL, 0, 0, NULL, NULL},
    {"\\\\?\\C:", "", FAKE_NONE, -1, EINVAL, 0, 0, NULL, NULL},
    {"\\\\?\\UNC\\server\\", "", FAKE_NONE, -1, EINVAL, 0, 0, NULL, NULL},
    {"\\\\.", "", FAKE_NONE, -1, EINVAL, 0, 0, NULL, NULL},
    {"\\\\.\\", "", FAKE_NONE, -1, EINVAL, 0, 0, NULL, NULL},
    {"\\\\.\\C:\\child", "", FAKE_NONE, -1, EINVAL, 0, 0, NULL, NULL},
    {"//./C:/child", "", FAKE_NONE, -1, EINVAL, 0, 0, NULL, NULL},
    {"\\\\.\\pipe\\name", "", FAKE_NONE, -1, EINVAL, 0, 0, NULL, NULL},
};

/* s, or "" for NULL, for the failure line. */
static const char *or_empty(const char *s)
{
    return s != NULL ? s : "";
}

/* Whether s is spelled want; a NULL want matches only a NULL s. */
static int same_path(const char *s, const char *want)
{
    if (want == NULL)
        return s == NULL;
    return s != NULL && strcmp(s, want) == 0;
}

/* Whether the last mkdirp() call returned rc with err and made the calls c
 * expects: the counts, the first lookup on the root and, when it creates a
 * directory, the last lookup and the create on that spelling. */
static int lookup_case_matches(const struct lookup_case *c, int rc, int err)
{
    if (rc != c->rc || err != c->err)
        return 0;
    if (fake.lookups != c->lookups || fake.creates != c->creates)
        return 0;
    if (c->eacces != NULL && fake.eacces_once != NULL)
        return 0;
    if (!same_path(fake.last_create, c->made))
        return 0;
    if (c->made != NULL && !same_path(fake.last_lookup, c->made))
        return 0;
    return c->lookups == 0 || same_path(fake.first_lookup, c->root);
}

/* Run mkdirp() on c->path over a fake filesystem that holds c->root as
 * c->kind: NULL, or the failure message after the calls on stderr. */
static char *run_lookup_case(const struct lookup_case *c)
{
    if (fake_reset(c->root, c->kind, c->eacces) != 0)
        return "preparing the fake filesystem must succeed";
    errno = 0;
    const int rc = mkdirp(c->path, 0770);
    const int err = rc == 0 ? 0 : errno;
    if (lookup_case_matches(c, rc, err))
        return NULL;
    const char *made = c->made != NULL ? c->made : "(none)";
    if (fprintf(stderr,
                "  mkdirp(\"%s\"): rc %d, errno %d, %d lookups (first \"%s\", last \"%s\"), %d "
                "creates (last \"%s\"); want rc %d, errno %d, %d lookups (first \"%s\"), %d "
                "creates (leaf \"%s\")\n",
                c->path, rc, err, fake.lookups, or_empty(fake.first_lookup),
                or_empty(fake.last_lookup), fake.creates, or_empty(fake.last_create), c->rc, c->err,
                c->lookups, c->root, c->creates, made) < 0)
        return "a root case failed and the failure could not be written to stderr";
    return "mkdirp must look up a volume root once, create a missing leaf by its own spelling "
           "and refuse an incomplete root before any lookup";
}

static char *test_mkdirp_root_lookups(void)
{
    char *msg = NULL;
    for (size_t i = 0; i < MU_TABLE_LEN(lookup_cases) && msg == NULL; i++)
        msg = run_lookup_case(&lookup_cases[i]);
    fake_clear();
    return msg;
}

/* A directory that exists is left alone: one lookup on the root, one on the
 * directory and no mkdir, so Windows cannot answer EACCES for a directory that
 * another process is scanning. */
static char *test_mkdirp_skips_existing_directory(void)
{
    char *msg = "preparing the fake filesystem must succeed";
    if (fake_reset("C:\\", FAKE_DIR, NULL) == 0 && fake_add("C:\\dir", FAKE_DIR) == 0) {
        const int rc = mkdirp("C:\\dir", 0770);
        msg = rc == 0 && fake.lookups == 2 && fake.creates == 0 ?
                  NULL :
                  "mkdirp must not call mkdir for a directory that exists";
    }
    fake_clear();
    return msg;
}

static const MuTest root_tests[] = {
    MU_TEST(test_mkdirp_root_lookups),
    MU_TEST(test_mkdirp_skips_existing_directory),
};
#endif

char *run_tests(void)
{
#ifdef _WIN32
    return mu_run_table(root_tests, MU_TABLE_LEN(root_tests));
#else
    /* meson registers this executable on Windows only. */
    mu_skipped = 1;
    return NULL;
#endif
}

/* NOLINTEND(modernize-use-nullptr) */
