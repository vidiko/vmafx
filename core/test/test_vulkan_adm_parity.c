/**
 *  Copyright 2026 luoye-cpu
 *
 * SPDX-License-Identifier: EUPL-1.2
 */

/*
 * adm CPU vs. Vulkan parity (ADR-3402, the integer path's acceptance gate).
 *
 * The Vulkan twin `adm_vulkan` runs the PoC-validated integer_adm.comp
 * shader — the fp64-free adm_angle_flag_i64() reformulation of the CPU's
 * angle predicate — and ports the CPU's conclude math line for line
 * (conclude_csf_den_host / conclude_cm_host), so this test asserts
 * equality, not a tolerance: every output of every case has the CPU's
 * bits, the per-scale numerators and denominators of `debug=true`
 * included.
 *
 * The shader requires shaderInt64 only, so the twin runs on Vulkan devices
 * without depending on the DPC++ runtime; the PoC validated the same module
 * bit-exact on an RTX 5080, an RTX 4060 Laptop and a Raptor Lake iGPU
 * (issue #3319).
 *
 * Skip behaviour: only a missing Vulkan loader / device / shaderInt64
 * capability (-ENOENT or -ENODEV) skips the Vulkan leg. Setup failures such
 * as -ENOMEM, -EIO or -ENOSYS are real test failures.
 */

#include <errno.h>
#include <math.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "test.h"
#include "test_fopen.h"
#include "adm_cm_row_overflow_frame.h"

#include "feature/feature_extractor.h"
#include "gpu_dispatch_env.h"
#include "libvmaf/libvmaf.h"
#include "libvmaf/libvmaf_vulkan.h"
#include "libvmaf/picture.h"

#ifndef VMAFX_TEST_PRIVATE_REGISTRY
#define VMAFX_TEST_PRIVATE_REGISTRY 1
#endif

#if VMAFX_TEST_PRIVATE_REGISTRY
#include "vulkan/common.h"
#endif

/* NOLINTBEGIN(modernize-use-nullptr): C translation unit. The fork builds C as
 * C23, where clang-tidy also proposes the `nullptr` keyword, but MSVC's
 * documented /std:clatest C23 feature set does not include `nullptr` and the
 * required Windows build compiles this TU with cl.exe, and this file mirrors
 * the C spelling of the surface it exercises. ADR-1138. */

/* Fixture geometry — large enough for the 4-scale ADM DWT pyramid. */
#ifndef FIXTURE_W
#define FIXTURE_W 256u
#endif
#ifndef FIXTURE_H
#define FIXTURE_H 144u
#endif

#define MAX_KEYS 32u

typedef struct Fixture {
    unsigned w;
    unsigned h;
    unsigned bpc;
    bool sparse;       /* a flat frame with isolated one-level dots instead of texture */
    bool row_overflow; /* adm_cm_row_overflow_frame.h instead of synthetic texture */
} Fixture;

/* Deterministic position hash for the sparse fixture. */
static unsigned position_hash(unsigned row, unsigned col, unsigned salt)
{
    unsigned x = row * 73856093u ^ col * 19349663u ^ salt * 83492791u;
    x ^= x >> 13;
    x *= 0x5bd1e995u;
    x ^= x >> 15;
    return x;
}

/* Luma of the textured fixture: a wrapping ramp with texture for the
 * reference; the distorted frame adds a position-dependent error, so every
 * scale has detail to lose and to mask. */
static unsigned textured_luma(unsigned row, unsigned col, bool distorted)
{
    unsigned v = ((row * 3u + col * 2u) & 0xFFu) ^ (((row >> 2) * (col >> 3)) & 0x1Fu);
    if (distorted)
        v += 9u + ((row * 5u + col * 7u) % 11u);
    return v;
}

/* Luma of the sparse fixture: mid grey with one sample in 200 raised by a
 * level, and a distorted frame that raises half of the samples by one more.
 * The reference bands are then almost empty, the denominator accumulators
 * are small integers, and their rounding shows in the score. */
static unsigned sparse_luma(unsigned row, unsigned col, bool distorted)
{
    unsigned v = 128u + (position_hash(row, col, 1u) % 200u == 0u ? 1u : 0u);
    if (distorted)
        v += position_hash(row, col, 2u) & 1u;
    return v;
}

static unsigned fixture_luma(const Fixture *fx, unsigned row, unsigned col, bool distorted)
{
    if (fx->row_overflow)
        return adm_row_overflow_sample(row, col, 255u);
    return fx->sparse ? sparse_luma(row, col, distorted) : textured_luma(row, col, distorted);
}

static void put_sample(VmafPicture *pic, unsigned plane, unsigned row, unsigned col, unsigned v)
{
    const unsigned peak = (1u << pic->bpc) - 1u;
    uint8_t *line = (uint8_t *)pic->data[plane] + (size_t)row * (size_t)pic->stride[plane];
    if (pic->bpc <= 8u) {
        line[col] = (uint8_t)(v > peak ? peak : v);
    } else {
        ((uint16_t *)line)[col] = (uint16_t)(v > peak ? peak : v);
    }
}

static int fill_picture(VmafPicture *pic, const Fixture *fx, bool distorted)
{
    int err = vmaf_picture_alloc(pic, VMAF_PIX_FMT_YUV420P, fx->bpc, fx->w, fx->h);
    if (err)
        return err;
    const unsigned gain = 1u << (fx->bpc - 8u);
    for (unsigned row = 0; row < pic->h[0]; row++) {
        for (unsigned col = 0; col < pic->w[0]; col++) {
            const unsigned v = fixture_luma(fx, row, col, distorted);
            put_sample(pic, 0u, row, col, v * gain);
        }
    }
    for (unsigned p = 1; p < 3; p++) {
        for (unsigned row = 0; row < pic->h[p]; row++) {
            for (unsigned col = 0; col < pic->w[p]; col++)
                put_sample(pic, p, row, col, 128u * gain);
        }
    }
    return 0;
}

static char *feed_one_frame(VmafContext *vmaf, const Fixture *fx)
{
    VmafPicture ref;
    VmafPicture dist;
    int err = fill_picture(&ref, fx, false);
    if (err)
        return "fill reference failed";
    err = fill_picture(&dist, fx, true);
    if (err) {
        (void)vmaf_picture_unref(&ref);
        return "fill distorted failed";
    }
    err = vmaf_read_pictures(vmaf, &ref, &dist, 0u);
    if (err)
        return "vmaf_read_pictures failed";
    return NULL;
}

/* One scoring run of the CPU `adm` or the Vulkan `adm_vulkan` extractor. */
typedef struct {
    bool use_vulkan;
    VmafContext *vmaf;
    VmafVulkanState *vk_state;
} AdmRun;

/* Ordinary device-free runs keep the skip. The dedicated Vulkan lane sets
 * this flag so a missing lavapipe fails the acceptance gate instead of
 * silently skipping the only parity comparison. */
static int require_vulkan_device(void)
{
    const char *value = vmaf_gpu_dispatch_env_get("VMAFX_VULKAN_TEST_REQUIRE_DEVICE");
    return value && *value && strcmp(value, "0") != 0;
}

/* Create the context (and the Vulkan state for the Vulkan twin). `*skipped`
 * is set when the Vulkan leg finds no device. The initializer is a parameter
 * so the loader-error cases can exercise this exact skip decision without a
 * real loader. */
typedef int (*VulkanStateInitFn)(VmafVulkanState **, VmafVulkanConfiguration);
static char *adm_run_init_with(AdmRun *run, int *skipped, VulkanStateInitFn init_fn)
{
    if (run->use_vulkan) {
        VmafVulkanConfiguration vk_cfg = {.device_index = -1, .flags = 0};
        const int vk_err = init_fn(&run->vk_state, vk_cfg);
        if (vk_err == -ENOENT || vk_err == -ENODEV) {
            if (require_vulkan_device()) {
                (void)fprintf(stderr, "[fail: Vulkan device required, init returned %d] ", vk_err);
                return "Vulkan device required by VMAFX_VULKAN_TEST_REQUIRE_DEVICE";
            }
            (void)fprintf(stderr, "[skip: no Vulkan device] ");
            *skipped = 1;
            return NULL;
        }
        if (vk_err || !run->vk_state) {
            (void)fprintf(stderr, "[fail: vmaf_vulkan_state_init returned %d] ", vk_err);
            return "vmaf_vulkan_state_init failed";
        }
    }
    VmafConfiguration cfg = {.log_level = VMAF_LOG_LEVEL_NONE};
    mu_assert("vmaf_init failed", !vmaf_init(&run->vmaf, cfg));
    if (run->use_vulkan) {
        mu_assert("vmaf_vulkan_import_state failed",
                  !vmaf_vulkan_import_state(run->vmaf, run->vk_state));
    }
    return NULL;
}

static char *adm_run_init(AdmRun *run, int *skipped)
{
    char *msg = adm_run_init_with(run, skipped, vmaf_vulkan_state_init);
    if (*skipped)
        mu_skipped = 1;
    return msg;
}

/* Open the run with `opts` (NULL for defaults). vmaf_use_feature() consumes
 * the dictionary even when registration fails for a known extractor, so only
 * the pre-registration path frees it here. */
static char *adm_run_close(AdmRun *run);

static char *adm_run_open(AdmRun *run, VmafFeatureDictionary *opts, int *skipped)
{
    *skipped = 0;
    char *msg = adm_run_init(run, skipped);
    if (msg || *skipped) {
        (void)adm_run_close(run);
        (void)vmaf_feature_dictionary_free(&opts);
        return msg;
    }
    const char *name = run->use_vulkan ? "adm_vulkan" : "adm";
    const int err = vmaf_use_feature(run->vmaf, name, opts);
    mu_assert("vmaf_use_feature failed", !err);
    return NULL;
}

/* Feed the fixture frame, flush, and read every key in `keys`. */
static char *adm_run_score(const AdmRun *run, const Fixture *fx, const char *const *keys,
                           size_t count, double *out)
{
    char *msg = feed_one_frame(run->vmaf, fx);
    if (msg)
        return msg;
    mu_assert("vmaf_read_pictures(EOS) failed", !vmaf_read_pictures(run->vmaf, NULL, NULL, 0));
    for (size_t k = 0; k < count; k++) {
        if (vmaf_feature_score_at_index(run->vmaf, keys[k], &out[k], 0u)) {
            (void)fprintf(stderr, "\nmissing feature-name key: %s (%s twin)\n", keys[k],
                          run->use_vulkan ? "Vulkan" : "CPU");
            return "ADM feature-name key not emitted";
        }
    }
    return NULL;
}

static char *adm_run_close(AdmRun *run)
{
    if (run->vmaf)
        mu_assert("vmaf_close failed", !vmaf_close(run->vmaf));
    if (run->vk_state)
        vmaf_vulkan_state_free(&run->vk_state);
    return NULL;
}

/* Score one frame on the CPU or Vulkan twin and read `keys` into `out`.
 * Without a Vulkan device the Vulkan leg is skipped and `out` stays NaN. */
static char *run_adm(bool use_vulkan, const Fixture *fx, VmafFeatureDictionary *opts,
                     const char *const *keys, size_t count, double *out)
{
    for (size_t k = 0; k < count; k++)
        out[k] = NAN;
    AdmRun run = {.use_vulkan = use_vulkan};
    int skipped = 0;
    char *msg = adm_run_open(&run, opts, &skipped);
    if (!msg && !skipped)
        msg = adm_run_score(&run, fx, keys, count, out);
    char *close_msg = adm_run_close(&run);
    return msg ? msg : close_msg;
}

/* Every key of the case equal on the CPU and the Vulkan twin, bit for bit;
 * a skipped Vulkan leg passes. */
static char *compare_runs(const char *what, const Fixture *fx, const char *const *keys,
                          size_t count, const double *cpu, const double *vk)
{
    if (isnan(vk[0]))
        return NULL;
    unsigned mismatches = 0u;
    for (size_t k = 0; k < count; k++) {
        mu_assert("CPU adm output is non-finite", isfinite(cpu[k]));
        if (cpu[k] == vk[k])
            continue;
        mismatches++;
        (void)fprintf(stderr, "\n%s %ux%u %u-bit %s: cpu=%.17g vulkan=%.17g delta=%.3e\n", what,
                      fx->w, fx->h, fx->bpc, keys[k], cpu[k], vk[k], fabs(cpu[k] - vk[k]));
    }
    mu_assert("adm_vulkan differs from the CPU extractor", mismatches == 0u);
    return NULL;
}

static VmafFeatureDictionary *opts_from(const char *const pairs[][2], size_t count)
{
    VmafFeatureDictionary *d = NULL;
    for (size_t i = 0; i < count; i++) {
        if (vmaf_feature_dictionary_set(&d, pairs[i][0], pairs[i][1])) {
            (void)vmaf_feature_dictionary_free(&d);
            return NULL;
        }
    }
    return d;
}

/* The five scores plus, with `debug=true`, the frame ratio and the sums it
 * is formed from. The Vulkan twin does not provide `aim` / `adm3` (draft
 * scope), so those keys stay out of every list here. `suffix` is the
 * feature-name suffix of the option set. */
#define ADM_SCORE_KEYS(suffix)                                                                     \
    "integer_adm2" suffix, "integer_adm_scale0" suffix, "integer_adm_scale1" suffix,               \
        "integer_adm_scale2" suffix, "integer_adm_scale3" suffix
#define ADM_DEBUG_KEYS(suffix)                                                                     \
    "integer_adm" suffix, "integer_adm_num" suffix, "integer_adm_den" suffix,                      \
        "integer_adm_num_scale0" suffix, "integer_adm_den_scale0" suffix,                          \
        "integer_adm_num_scale1" suffix, "integer_adm_den_scale1" suffix,                          \
        "integer_adm_num_scale2" suffix, "integer_adm_den_scale2" suffix,                          \
        "integer_adm_num_scale3" suffix, "integer_adm_den_scale3" suffix

static VmafFeatureDictionary *debug_opts(void)
{
    static const char *const pairs[][2] = {{"debug", "true"}};
    return opts_from(pairs, 1u);
}

static const char *const DEBUG_KEYS[] = {
    "VMAF_integer_feature_adm2_score",
    "integer_adm_scale0",
    "integer_adm_scale1",
    "integer_adm_scale2",
    "integer_adm_scale3",
    ADM_DEBUG_KEYS(""),
};
#define NUM_DEBUG_KEYS (sizeof(DEBUG_KEYS) / sizeof(DEBUG_KEYS[0]))

/* The default model `vmaf_v1.0.16_3d0h` asks integer ADM for
 * VMAF_integer_feature_adm3_score with exactly these options. The
 * feature-name key both twins must emit is the fully-suffixed form below:
 * a twin whose option table is missing one entry emits a shorter key and
 * the comparison misses. */
static VmafFeatureDictionary *model_opts(void)
{
    static const char *const pairs[][2] = {
        {"adm_csf_mode", "2"},  {"adm_dlm_weight", "0.7"},    {"adm_enhn_gain_limit", "1.0"},
        {"adm_min_val", "0.5"}, {"adm_noise_weight", "0.02"}, {"adm_p_norm", "2.0"},
    };
    return opts_from(pairs, sizeof(pairs) / sizeof(pairs[0]));
}

static char *check_exact(const char *what, const Fixture *fx,
                         VmafFeatureDictionary *(*make_opts)(void), const char *const *keys,
                         size_t count)
{
    double cpu[MAX_KEYS];
    double vk[MAX_KEYS];
    mu_assert("check_exact: too many keys", count <= MAX_KEYS);
    char *msg = run_adm(false, fx, make_opts ? make_opts() : NULL, keys, count, cpu);
    if (!msg)
        msg = run_adm(true, fx, make_opts ? make_opts() : NULL, keys, count, vk);
    return msg ? msg : compare_runs(what, fx, keys, count, cpu, vk);
}

#if VMAFX_TEST_PRIVATE_REGISTRY
static bool same_text(const char *a, const char *b)
{
    if (!a || !b)
        return a == b;
    return !strcmp(a, b);
}

/* mu_assert() returns its message pointer, so a failure message must outlive
 * the loop iteration that formatted it. Keep the message constant and print
 * the offending option to stderr instead of formatting into a static buffer. */
#define OPTION_ASSERT(what, ok)                                                                    \
    do {                                                                                           \
        if (!(ok)) {                                                                               \
            (void)fprintf(stderr, "adm_vulkan option %s: %s\n", c->name, what);                    \
            return "adm_vulkan option table differs from adm (see stderr)";                        \
        }                                                                                          \
    } while (0)

/* The twin retains every CPU option's name, alias, range and FEATURE_PARAM
 * bit; it may only add VMAF_OPT_FLAG_DEFAULT_ONLY. A drift here silently
 * changes the model's collector keys or accepts a value the draft ignores. */
static char *test_adm_vulkan_option_table_matches_cpu(void)
{
    const VmafFeatureExtractor *cpu = vmaf_get_feature_extractor_by_name("adm");
    const VmafFeatureExtractor *vk = vmaf_get_feature_extractor_by_name("adm_vulkan");
    mu_assert("adm and adm_vulkan must be registered", cpu && vk && cpu->options && vk->options);

    for (unsigned i = 0;; i++) {
        const VmafOption *c = &cpu->options[i];
        const VmafOption *v = &vk->options[i];
        if (!c->name || !v->name) {
            mu_assert("adm_vulkan option table has a different length", !c->name && !v->name);
            break;
        }
        OPTION_ASSERT("name", !strcmp(c->name, v->name));
        OPTION_ASSERT("alias", same_text(c->alias, v->alias));
        OPTION_ASSERT("type", c->type == v->type);
        switch (c->type) {
        case VMAF_OPT_TYPE_BOOL:
            OPTION_ASSERT("default", c->default_val.b == v->default_val.b);
            break;
        case VMAF_OPT_TYPE_INT:
            OPTION_ASSERT("default", c->default_val.i == v->default_val.i);
            break;
        case VMAF_OPT_TYPE_DOUBLE:
            OPTION_ASSERT("default", c->default_val.d == v->default_val.d);
            break;
        case VMAF_OPT_TYPE_STRING:
            OPTION_ASSERT("default", same_text(c->default_val.s, v->default_val.s));
            break;
        }
        OPTION_ASSERT("range", c->min == v->min && c->max == v->max);
        OPTION_ASSERT("flags", (v->flags & ~VMAF_OPT_FLAG_DEFAULT_ONLY) == c->flags);
    }
    return NULL;
}
#endif /* VMAFX_TEST_PRIVATE_REGISTRY */

/* The exact cases, one per fixture; the debug case carries the per-scale
 * sums (the strongest bit-exactness witness). The non-default-option and
 * 10-bit drafts are refusal cases: the twin honours the default
 * configuration only (see #3319 Known follow-ups). */
static char *test_adm_vulkan_textured_debug_exact(void)
{
    const Fixture fx = {FIXTURE_W, FIXTURE_H, 8u, false, false};
    return check_exact("adm vulkan textured debug", &fx, debug_opts, DEBUG_KEYS, NUM_DEBUG_KEYS);
}

/* The CPU row-total fixture produces a scale-0 CM row total above INT64_MAX;
 * the Vulkan shader must keep that accumulation unsigned like
 * adm_cm_round_row_total_s0() does. */
static char *test_adm_vulkan_row_overflow_debug_exact(void)
{
    const Fixture fx = {64u, 64u, 8u, false, true};
    return check_exact("adm vulkan row overflow debug", &fx, debug_opts, DEBUG_KEYS,
                       NUM_DEBUG_KEYS);
}

/* The file fixtures: the natural-content yuv420p8 pairs the SYCL and
 * no-reference oracles already share (testdata/ref_576x324_48f.yuv and
 * ref_640x480_48f.yuv), 48 frames each. The synthetic fixtures above cover
 * two single frames at 256x144; these two cases run both twins across real
 * content at larger geometries, where the per-scale accumulators carry
 * magnitudes the tiny frames never reach. The closed duplicate draft's
 * committed evidence (#3333, now superseded by this PR) produced CPU
 * references on exactly these fixtures and noted that both CPU anchors agree
 * on them, so this gate is the geometry/content witness, not an
 * own-tap-wrap discriminator. */

#define FILE_FRAMES 48u

typedef struct FileFixture {
    unsigned w;
    unsigned h;
    const char *ref;
    const char *dis;
} FileFixture;

/* Read one plane of an 8-bit yuv420p frame straight into a picture,
 * honouring the picture stride. */
static int read_plane(FILE *f, VmafPicture *pic, unsigned plane)
{
    uint8_t *base = (uint8_t *)pic->data[plane];
    for (unsigned row = 0; row < pic->h[plane]; row++) {
        if (fread(base + (size_t)row * pic->stride[plane], 1u, pic->w[plane], f) != pic->w[plane])
            return -1;
    }
    return 0;
}

static char *read_file_frame(FILE *f, const FileFixture *fx, VmafPicture *pic)
{
    if (vmaf_picture_alloc(pic, VMAF_PIX_FMT_YUV420P, 8u, fx->w, fx->h))
        return "picture alloc failed";
    for (unsigned p = 0; p < 3u; p++) {
        if (read_plane(f, pic, p)) {
            (void)vmaf_picture_unref(pic);
            return "fixture truncated";
        }
    }
    return NULL;
}

/* Score `FILE_FRAMES` frames of the file fixture on one anchor and read every
 * key of every frame into `out` ([frame][key], indexed scores). One context
 * and one feature open for the whole run, exactly how the CLI consumes the
 * same files. */
typedef struct AdmFileResults {
    double values[FILE_FRAMES][MAX_KEYS];
} AdmFileResults;

static char *read_frame_pair(FILE *fref, FILE *fdis, const FileFixture *fx, VmafPicture *ref,
                             VmafPicture *dist)
{
    char *msg = read_file_frame(fref, fx, ref);
    if (msg)
        return msg;
    msg = read_file_frame(fdis, fx, dist);
    if (msg)
        (void)vmaf_picture_unref(ref);
    return msg;
}

static char *run_adm_file(bool use_vulkan, const FileFixture *fx, VmafFeatureDictionary *opts,
                          const char *const *keys, size_t count, AdmFileResults *out)
{
    for (unsigned i = 0; i < FILE_FRAMES; i++)
        for (size_t k = 0; k < count; k++)
            out->values[i][k] = NAN;
    AdmRun run = {.use_vulkan = use_vulkan};
    int skipped = 0;
    char *msg = adm_run_open(&run, opts, &skipped);
    if (msg || skipped)
        return msg;
    FILE *fref = vmaf_test_fopen(fx->ref, "rb");
    FILE *fdis = fref ? vmaf_test_fopen(fx->dis, "rb") : NULL;
    if (!fref || !fdis) {
        if (fref)
            fclose(fref);
        if (fdis)
            fclose(fdis);
        adm_run_close(&run);
        return "fixture yuv missing";
    }
    for (unsigned i = 0; i < FILE_FRAMES && !msg; i++) {
        VmafPicture ref;
        VmafPicture dist;
        msg = read_frame_pair(fref, fdis, fx, &ref, &dist);
        if (!msg) {
            const int err = vmaf_read_pictures(run.vmaf, &ref, &dist, i);
            if (err) {
                (void)fprintf(stderr, "\n%s: vmaf_read_pictures frame %u err=%d\n",
                              use_vulkan ? "vulkan" : "cpu", i, err);
                msg = "vmaf_read_pictures failed";
            }
        }
    }
    if (fref)
        fclose(fref);
    if (fdis)
        fclose(fdis);
    if (!msg) {
        const int err = vmaf_read_pictures(run.vmaf, NULL, NULL, 0);
        if (err) {
            (void)fprintf(stderr, "\n%s: vmaf_read_pictures(EOS) err=%d\n",
                          use_vulkan ? "vulkan" : "cpu", err);
            msg = "vmaf_read_pictures(EOS) failed";
        }
    }
    for (unsigned i = 0; i < FILE_FRAMES && !msg; i++) {
        for (size_t k = 0; k < count; k++) {
            if (vmaf_feature_score_at_index(run.vmaf, keys[k], &out->values[i][k], i)) {
                (void)fprintf(stderr, "\nmissing feature-name key: %s frame %u (%s twin)\n",
                              keys[k], i, use_vulkan ? "Vulkan" : "CPU");
                msg = "ADM feature-name key not emitted";
                break;
            }
        }
    }
    char *close_msg = adm_run_close(&run);
    return msg ? msg : close_msg;
}

static char *check_file_exact(const char *what, const FileFixture *fx)
{
    AdmFileResults cpu;
    AdmFileResults vk;
    char *msg = run_adm_file(false, fx, debug_opts(), DEBUG_KEYS, NUM_DEBUG_KEYS, &cpu);
    if (!msg)
        msg = run_adm_file(true, fx, debug_opts(), DEBUG_KEYS, NUM_DEBUG_KEYS, &vk);
    if (msg)
        return msg;
    if (isnan(vk.values[0][0]))
        return NULL; /* skipped: no Vulkan device */
    for (unsigned i = 0; i < FILE_FRAMES; i++) {
        unsigned mismatches = 0u;
        for (size_t k = 0; k < NUM_DEBUG_KEYS; k++) {
            mu_assert("CPU adm output is non-finite", isfinite(cpu.values[i][k]));
            if (cpu.values[i][k] == vk.values[i][k])
                continue;
            mismatches++;
            (void)fprintf(stderr, "\n%s frame %u %s: cpu=%.17g vulkan=%.17g delta=%.3e\n", what, i,
                          DEBUG_KEYS[k], cpu.values[i][k], vk.values[i][k],
                          fabs(cpu.values[i][k] - vk.values[i][k]));
        }
        mu_assert("adm_vulkan differs from the CPU extractor on the file fixture",
                  mismatches == 0u);
    }
    return NULL;
}

static char *test_adm_vulkan_fixture576_debug_exact(void)
{
    const FileFixture fx = {576u, 324u, VULKAN_ADM_TESTDATA_DIR "/ref_576x324_48f.yuv",
                            VULKAN_ADM_TESTDATA_DIR "/dis_576x324_48f.yuv"};
    return check_file_exact("adm vulkan fixture 576x324", &fx);
}

static char *test_adm_vulkan_fixture640_debug_exact(void)
{
    const FileFixture fx = {640u, 480u, VULKAN_ADM_TESTDATA_DIR "/ref_640x480_48f.yuv",
                            VULKAN_ADM_TESTDATA_DIR "/dis_640x480_48f.yuv"};
    return check_file_exact("adm vulkan fixture 640x480", &fx);
}

static char *test_adm_vulkan_sparse_debug_exact(void)
{
    const Fixture fx = {FIXTURE_W, FIXTURE_H, 8u, true, false};
    return check_exact("adm vulkan sparse debug", &fx, debug_opts, DEBUG_KEYS, NUM_DEBUG_KEYS);
}

/* The draft twin is 8-bit 4:2:0 only (a 10-bit port is a #3319 known
 * follow-up); a 10-bit frame must be refused cleanly instead of scoring:
 * the registration succeeds but the frame read fails. */
static char *test_adm_vulkan_10bit_refused(void)
{
    AdmRun run = {.use_vulkan = true};
    int skipped = 0;
    char *msg = adm_run_init(&run, &skipped);
    if (msg || skipped) {
        (void)adm_run_close(&run);
        return msg;
    }
    mu_assert("10-bit adm_vulkan registration must succeed",
              !vmaf_use_feature(run.vmaf, "adm_vulkan", debug_opts()));
    const Fixture fx = {FIXTURE_W, FIXTURE_H, 10u, false, false};
    VmafPicture ref;
    VmafPicture dist;
    mu_assert("fill 10-bit reference failed", !fill_picture(&ref, &fx, false));
    mu_assert("fill 10-bit distorted failed", !fill_picture(&dist, &fx, true));
    const int err = vmaf_read_pictures(run.vmaf, &ref, &dist, 0u);
    vmaf_close(run.vmaf);
    vmaf_vulkan_state_free(&run.vk_state);
    mu_assert("10-bit adm_vulkan frame must be refused", err != 0);
    return NULL;
}

/* The draft twin honours the default configuration only; a non-default
 * option set must be refused cleanly (the CPU twin scores it — the
 * options plumbed through check_default_configuration are a #3319 known
 * follow-up). Assert the refusal instead of comparing scores. */
#if VMAFX_TEST_PRIVATE_REGISTRY
static char *test_adm_vulkan_10bit_falls_back(void)
{
    VmafFeatureExtractor *vk = vmaf_get_feature_extractor_by_name("adm_vulkan");
    mu_assert("adm_vulkan must be registered with a context check",
              vk && vk->context_check && vk->context_fallback_name);
    mu_assert("adm_vulkan must fall back to the CPU adm",
              !strcmp(vk->context_fallback_name, "adm"));

    const int ten_bit = vk->context_check(vk, VMAF_PIX_FMT_YUV420P, 10u, FIXTURE_W, FIXTURE_H);
    mu_assert("10-bit adm_vulkan must probe as ENOTSUP", ten_bit == -ENOTSUP);
    const int eight_bit = vk->context_check(vk, VMAF_PIX_FMT_YUV420P, 8u, FIXTURE_W, FIXTURE_H);
    mu_assert("8-bit 4:2:0 adm_vulkan must probe as supported", eight_bit == 0);
    return NULL;
}

/* A model-selected Vulkan twin must refuse a frame whose staging buffers
 * exceed maxStorageBufferRange before keeping the device, so the engine can
 * fall back to the CPU twin instead of failing in create_work_buffers(). */
static char *test_adm_vulkan_oversized_frame_falls_back(void)
{
    AdmRun run = {.use_vulkan = true};
    int skipped = 0;
    char *msg = adm_run_init(&run, &skipped);
    if (msg || skipped) {
        (void)adm_run_close(&run);
        return msg;
    }
    mu_assert("adm_vulkan registration must succeed",
              !vmaf_use_feature(run.vmaf, "adm_vulkan", NULL));
    VmafFeatureExtractor *vk = vmaf_get_feature_extractor_by_name("adm_vulkan");
    mu_assert("adm_vulkan must be registered", vk && vk->context_check);
    VmafVulkanState *const saved_state = vk->vulkan_state;
    vk->vulkan_state = run.vk_state;
    const int oversized = vk->context_check(vk, VMAF_PIX_FMT_YUV420P, 8u, 1000000u, 1000000u);
    vk->vulkan_state = saved_state;
    (void)adm_run_close(&run);
    mu_assert("oversized adm_vulkan frame must probe as ENOTSUP", oversized == -ENOTSUP);
    return NULL;
}
#endif /* VMAFX_TEST_PRIVATE_REGISTRY */

#if VMAFX_TEST_PRIVATE_REGISTRY
/* The 256x144 fixture needs 180 workgroups in X (3 * 60 rows), so lowering
 * the device limit to 1 guarantees the stage-3 check runs. The other limits
 * stay real, so this can only be refused by set_accum_geometry(), not by the
 * bring-up capability gate. */
static char *test_adm_vulkan_stage3_limit_refused(void)
{
    VmafVulkanConfiguration vk_cfg = {.device_index = -1, .flags = 0};
    VmafVulkanState *state = NULL;
    int err = vmaf_vulkan_state_init(&state, vk_cfg);
    if (err == -ENOENT || err == -ENODEV) {
        if (require_vulkan_device()) {
            (void)fprintf(stderr, "[fail: Vulkan device required, init returned %d] ", err);
            return "Vulkan device required by VMAFX_VULKAN_TEST_REQUIRE_DEVICE";
        }
        (void)fprintf(stderr, "[skip: no Vulkan device] ");
        mu_skipped = 1;
        return NULL;
    }
    mu_assert("vmaf_vulkan_state_init failed", !err && state);

    VmafContext *vmaf = NULL;
    VmafConfiguration cfg = {.log_level = VMAF_LOG_LEVEL_NONE};
    mu_assert("vmaf_init failed", !vmaf_init(&vmaf, cfg));
    mu_assert("vmaf_vulkan_import_state failed", !vmaf_vulkan_import_state(vmaf, state));

    /* Leave every limit but the stage-3 dispatch width at its real value. */
    state->props.limits.maxComputeWorkGroupCount[0] = 1u;
    mu_assert("vmaf_use_feature failed", !vmaf_use_feature(vmaf, "adm_vulkan", NULL));

    Fixture fx = {.w = FIXTURE_W, .h = FIXTURE_H, .bpc = 8};
    VmafPicture ref;
    VmafPicture dist;
    mu_assert("fill reference failed", !fill_picture(&ref, &fx, false));
    mu_assert("fill distorted failed", !fill_picture(&dist, &fx, true));
    err = vmaf_read_pictures(vmaf, &ref, &dist, 0u);
    mu_assert("stage-3 dispatch limit must refuse with -ENODEV", err == -ENODEV);
    mu_assert("vmaf_close failed", !vmaf_close(vmaf));
    vmaf_vulkan_state_free(&state);
    mu_assert("state must be released", state == NULL);
    return NULL;
}
#endif /* VMAFX_TEST_PRIVATE_REGISTRY */

static int init_broken_loader(VmafVulkanState **state, VmafVulkanConfiguration cfg)
{
    (void)state;
    (void)cfg;
    return -EIO;
}

static int init_missing_loader(VmafVulkanState **state, VmafVulkanConfiguration cfg)
{
    (void)state;
    (void)cfg;
    return -ENOENT;
}

/* The loader-error contract is expressed by this exact skip decision: -EIO
 * must fail, only -ENOENT/-ENODEV may skip. A missing loader is optional in
 * this process because the dedicated loader tests drive the real branches. */
static char *test_adm_vulkan_loader_errors_not_skipped(void)
{
    AdmRun broken = {.use_vulkan = true};
    int skipped = 0;
    char *msg = adm_run_init_with(&broken, &skipped, init_broken_loader);
    mu_assert("broken loader must fail", msg != NULL);
    mu_assert("broken loader must not set skipped", skipped == 0);

    if (!require_vulkan_device()) {
        AdmRun missing = {.use_vulkan = true};
        skipped = 0;
        msg = adm_run_init_with(&missing, &skipped, init_missing_loader);
        mu_assert("missing loader must skip", !msg && skipped);
    }
    return NULL;
}

static char *test_adm_vulkan_model_options_refused(void)
{
    AdmRun run = {.use_vulkan = true};
    int skipped = 0;
    char *msg = adm_run_init(&run, &skipped);
    if (msg || skipped) {
        (void)adm_run_close(&run);
        return msg;
    }
    mu_assert("model-option adm_vulkan registration must succeed",
              !vmaf_use_feature(run.vmaf, "adm_vulkan", model_opts()));
    const Fixture fx = {FIXTURE_W, FIXTURE_H, 8u, false, false};
    VmafPicture ref;
    VmafPicture dist;
    mu_assert("fill model-option reference failed", !fill_picture(&ref, &fx, false));
    mu_assert("fill model-option distorted failed", !fill_picture(&dist, &fx, true));
    const int err = vmaf_read_pictures(run.vmaf, &ref, &dist, 0u);
    vmaf_close(run.vmaf);
    vmaf_vulkan_state_free(&run.vk_state);
    mu_assert("model-option adm_vulkan frame must be refused", err != 0);
    return NULL;
}

char *run_tests(void)
{
    mu_run_test(test_adm_vulkan_loader_errors_not_skipped);
#if VMAFX_TEST_PRIVATE_REGISTRY
    mu_run_test(test_adm_vulkan_option_table_matches_cpu);
#endif
    mu_run_test(test_adm_vulkan_textured_debug_exact);
    mu_run_test(test_adm_vulkan_row_overflow_debug_exact);
    mu_run_test(test_adm_vulkan_sparse_debug_exact);
    mu_run_test(test_adm_vulkan_fixture576_debug_exact);
    mu_run_test(test_adm_vulkan_fixture640_debug_exact);
    mu_run_test(test_adm_vulkan_10bit_refused);
#if VMAFX_TEST_PRIVATE_REGISTRY
    mu_run_test(test_adm_vulkan_10bit_falls_back);
    mu_run_test(test_adm_vulkan_oversized_frame_falls_back);
    mu_run_test(test_adm_vulkan_stage3_limit_refused);
#endif
    mu_run_test(test_adm_vulkan_model_options_refused);
    return NULL;
}
