/**
 *
 *  Copyright 2016-2026 Netflix, Inc.
 *  Copyright 2026 Lusoris
 *  SPDX-License-Identifier: BSD-2-Clause-Patent
 *
 *     Licensed under the BSD+Patent License (the "License");
 *     you may not use this file except in compliance with the License.
 *     You may obtain a copy of the License at
 *
 *         https://opensource.org/licenses/BSDplusPatent
 *
 *     Unless required by applicable law or agreed to in writing, software
 *     distributed under the License is distributed on an "AS IS" BASIS,
 *     WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 *     See the License for the specific language governing permissions and
 *     limitations under the License.
 *
 */

/*
 * Direct AVX-512 parity tests for the motion feature (ADR-0854).
 *
 * Coverage gap closed:
 *   The prior audit (`test_motion_v2_simd.c`) exercised only the
 *   `motion_score_pipeline_16_avx2` path via the AVX2 gate.  AVX-512
 *   paths were only reachable indirectly through the Netflix golden-data
 *   tests, which do not assert bit-exactness at the kernel level and run
 *   at full-frame granularity.  This file adds direct unit coverage for:
 *
 *     - motion_score_pipeline_8_avx512   (motion_v2_avx512.c)
 *     - motion_score_pipeline_16_avx512  (motion_v2_avx512.c)
 *     - sad_avx512                       (motion_avx512.c)
 *     - y_convolution_8_avx512           (motion_avx512.c)
 *     - y_convolution_16_avx512          (motion_avx512.c)
 *     - x_convolution_16_avx512          (motion_avx512.c)
 *
 * Scalar references used for comparison:
 *   - motion_score_pipeline_{8,16}: local duplicates of the integer_motion_v2
 *     scalar path (same `static` scope workaround as test_motion_v2_simd.c).
 *   - y_convolution_8, y_convolution_16, x_convolution_16, sad_c: the static
 *     scalar functions defined in integer_motion.c cannot be called from
 *     outside TU scope, so local scalar reimplementations are provided.
 *     They are line-for-line mirrors to ensure the comparison is fair.
 *
 * Bit-exactness contract (ADR-0138 / ADR-0139):
 *   All six kernels are expected to produce output that is bit-identical
 *   to their scalar references on the same input.  Tests use
 *   `SIMD_BITEXACT_ASSERT_MEMCMP` (byte-level comparison) for array
 *   outputs and exact `uint64_t` equality for scalar SAD outputs.
 *   Any divergence is a correctness regression, not a tolerance issue.
 *
 * ISA gate:
 *   All tests call `simd_test_have_avx512()` (added to
 *   simd_bitexact_test.h by this PR) and return NULL (SKIP) when the
 *   host CPU does not expose VMAF_X86_CPU_FLAG_AVX512.
 */

#include <inttypes.h>
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "config.h"
#include "mu_table.h"
#include "test.h"
/* clang-format off */
#include "simd_bitexact_test.h"
/* clang-format on */

#if ARCH_X86
#include "feature/integer_motion.h"
#include "picture.h"
#include "feature/x86/motion_avx2.h"
#include "feature/x86/motion_avx512.h"
#include "libvmaf/picture.h"
#include "common/alignment.h"

/* NOLINTBEGIN(modernize-use-nullptr): C translation unit. The fork builds C as
 * C23, where clang-tidy also proposes the `nullptr` keyword, but MSVC's
 * documented /std:clatest C23 feature set does not include `nullptr` while the
 * required Windows build compiles this TU with cl.exe, and this file mirrors
 * the C spelling of the surface it exercises. ADR-1138. */
#endif

/* -----------------------------------------------------------------------
 * Fixture dimensions.  Chosen to:
 *   - exercise the SIMD body (w >= 64 for y_conv_8, w >= 32 for y_conv_16,
 *     w >= 32 for x_conv_16, w >= 32 for pipeline_8, w >= 16 for
 *     pipeline_16) AND
 *   - include a non-SIMD-multiple tail (w=80 has tail=16 for 64-wide y_conv_8
 *     and tail=16 for 32-wide y_conv_16/x_conv_16/pipeline_16).
 *   - sufficient height for the vertical-edge mirror regions (h >= 5).
 * ----------------------------------------------------------------------- */
#define TEST_W 80u
#define TEST_H 12u
/* Widened once, so every size and loop bound below is computed in size_t. */
#define TEST_PIXELS ((size_t)TEST_W * (size_t)TEST_H)
#define ALIGN_BYTES 64u

/* -----------------------------------------------------------------------
 * Scalar reference: motion_score_pipeline_8.
 *
 * Mirrors the integer_motion_v2.c 8-bit pipeline.  The function is
 * duplicated here because the upstream symbol has `static` linkage.
 * ----------------------------------------------------------------------- */
#if ARCH_X86

static inline int mirror_idx_ref(int idx, int size)
{
    if (idx < 0)
        return -idx;
    if (idx >= size)
        return 2 * size - idx - 2;
    return idx;
}

static uint64_t pipeline_8_scalar(const uint8_t *prev, ptrdiff_t prev_stride, const uint8_t *cur,
                                  ptrdiff_t cur_stride, int32_t *y_row, unsigned w, unsigned h,
                                  unsigned bpc)
{
    (void)bpc;
    const int radius = filter_width / 2;
    const int32_t x_round = 1 << 15;
    uint64_t sad = 0;

    for (unsigned i = 0; i < h; i++) {
        int32_t any_nonzero = 0;
        for (unsigned j = 0; j < w; j++) {
            int32_t accum = 0;
            for (int k = 0; k < filter_width; k++) {
                const int row = mirror_idx_ref((int)i - radius + k, (int)h);
                const int32_t diff =
                    (int32_t)prev[row * prev_stride + j] - (int32_t)cur[row * cur_stride + j];
                accum += (int32_t)filter[k] * diff;
            }
            y_row[j] = (accum + (1 << 7)) >> 8;
            any_nonzero |= y_row[j];
        }

        if (!any_nonzero)
            continue;

        uint32_t row_sad = 0;
        for (unsigned j = 0; j < w; j++) {
            int64_t accum = 0;
            for (int k = 0; k < filter_width; k++) {
                const int col = mirror_idx_ref((int)j - radius + k, (int)w);
                accum += (int64_t)filter[k] * y_row[col];
            }
            int32_t val = (int32_t)((accum + x_round) >> 16);
            row_sad += (uint32_t)abs(val);
        }
        sad += row_sad;
    }
    return sad;
}

/* -----------------------------------------------------------------------
 * Scalar reference: motion_score_pipeline_16.
 * (Also duplicated in test_motion_v2_simd.c; reproduced here for
 * locality so this TU compiles standalone.)
 * ----------------------------------------------------------------------- */
static uint64_t pipeline_16_scalar(const uint8_t *prev_u8, ptrdiff_t prev_stride,
                                   const uint8_t *cur_u8, ptrdiff_t cur_stride, int32_t *y_row,
                                   unsigned w, unsigned h, unsigned bpc)
{
    const uint16_t *prev = (const uint16_t *)prev_u8;
    const uint16_t *cur = (const uint16_t *)cur_u8;
    const ptrdiff_t p_stride = prev_stride / 2;
    const ptrdiff_t c_stride = cur_stride / 2;

    const int radius = filter_width / 2;
    const int64_t y_round = (int64_t)1 << (bpc - 1);
    const int32_t x_round = 1 << 15;
    uint64_t sad = 0;

    for (unsigned i = 0; i < h; i++) {
        int32_t any_nonzero = 0;
        for (unsigned j = 0; j < w; j++) {
            int64_t accum = 0;
            for (int k = 0; k < filter_width; k++) {
                const int row = mirror_idx_ref((int)i - radius + k, (int)h);
                const int32_t diff =
                    (int32_t)prev[row * p_stride + j] - (int32_t)cur[row * c_stride + j];
                accum += (int64_t)filter[k] * diff;
            }
            y_row[j] = (int32_t)((accum + y_round) >> bpc);
            any_nonzero |= y_row[j];
        }

        if (!any_nonzero)
            continue;

        uint32_t row_sad = 0;
        for (unsigned j = 0; j < w; j++) {
            int64_t accum = 0;
            for (int k = 0; k < filter_width; k++) {
                const int col = mirror_idx_ref((int)j - radius + k, (int)w);
                accum += (int64_t)filter[k] * y_row[col];
            }
            int32_t val = (int32_t)((accum + x_round) >> 16);
            row_sad += (uint32_t)abs(val);
        }
        sad += row_sad;
    }
    return sad;
}

/* -----------------------------------------------------------------------
 * Scalar reference: y_convolution_8.
 * Mirrors integer_motion.c::y_convolution_8 (static linkage; copy here).
 * ----------------------------------------------------------------------- */
static inline uint32_t scalar_edge_8(const uint8_t *src, int height, int stride, int i, int j)
{
    const int radius = filter_width / 2;
    uint32_t accum = 0;
    for (int k = 0; k < filter_width; ++k) {
        int i_tap = i - radius + k;
        if (i_tap < 0) {
            i_tap = -i_tap;
        } else if (i_tap >= height) {
            i_tap = height - (i_tap - height + 2);
        }
        accum += filter[k] * src[i_tap * stride + j];
    }
    return accum;
}

static void y_conv_8_scalar(void *src, uint16_t *dst, unsigned width, unsigned height,
                            ptrdiff_t src_stride, ptrdiff_t dst_stride, unsigned inp_size_bits)
{
    (void)inp_size_bits;
    const unsigned radius = filter_width / 2;
    const unsigned top_edge = vmaf_ceiln(radius, 1);
    const unsigned bottom_edge = vmaf_floorn(height - (filter_width - radius), 1);
    const unsigned shift_var = 8;
    const unsigned add_before_shift = (unsigned)(1 << (shift_var - 1));

    for (unsigned i = 0; i < top_edge; i++) {
        for (unsigned j = 0; j < width; ++j) {
            dst[i * dst_stride + j] =
                (uint16_t)((scalar_edge_8(src, (int)height, (int)src_stride, (int)i, (int)j) +
                            add_before_shift) >>
                           shift_var);
        }
    }

    uint8_t *src_p = (uint8_t *)src + (top_edge - radius) * src_stride;
    for (unsigned i = top_edge; i < bottom_edge; i++) {
        uint8_t *src_p1 = src_p;
        for (unsigned j = 0; j < width; ++j) {
            uint8_t *src_p2 = src_p1;
            uint32_t accum = 0;
            for (int k = 0; k < filter_width; ++k) {
                accum += filter[k] * (*src_p2);
                src_p2 += src_stride;
            }
            dst[i * dst_stride + j] = (uint16_t)((accum + add_before_shift) >> shift_var);
            src_p1++;
        }
        src_p += src_stride;
    }

    for (unsigned i = bottom_edge; i < height; i++) {
        for (unsigned j = 0; j < width; ++j) {
            dst[i * dst_stride + j] =
                (uint16_t)((scalar_edge_8(src, (int)height, (int)src_stride, (int)i, (int)j) +
                            add_before_shift) >>
                           shift_var);
        }
    }
}

/* -----------------------------------------------------------------------
 * Scalar reference: y_convolution_16.
 * Mirrors integer_motion.c::y_convolution_16.
 * ----------------------------------------------------------------------- */
static void y_conv_16_scalar(void *src, uint16_t *dst, unsigned width, unsigned height,
                             ptrdiff_t src_stride, ptrdiff_t dst_stride, unsigned inp_size_bits)
{
    const unsigned radius = filter_width / 2;
    const unsigned top_edge = vmaf_ceiln(radius, 1);
    const unsigned bottom_edge = vmaf_floorn(height - (filter_width - radius), 1);
    const unsigned add_before_shift = (unsigned)(1 << (inp_size_bits - 1));
    const unsigned shift_var = inp_size_bits;

    uint16_t *src_u16 = (uint16_t *)src;
    for (unsigned i = 0; i < top_edge; i++) {
        for (unsigned j = 0; j < width; ++j) {
            dst[i * dst_stride + j] = (uint16_t)((edge_16(false, src_u16, (int)width, (int)height,
                                                          (int)src_stride, (int)i, (int)j) +
                                                  add_before_shift) >>
                                                 shift_var);
        }
    }

    uint16_t *src_p = src_u16 + (top_edge - radius) * src_stride;
    for (unsigned i = top_edge; i < bottom_edge; i++) {
        uint16_t *src_p1 = src_p;
        for (unsigned j = 0; j < width; ++j) {
            uint16_t *src_p2 = src_p1;
            uint32_t accum = 0;
            for (int k = 0; k < filter_width; ++k) {
                accum += filter[k] * (*src_p2);
                src_p2 += src_stride;
            }
            dst[i * dst_stride + j] = (uint16_t)((accum + add_before_shift) >> shift_var);
            src_p1++;
        }
        src_p += src_stride;
    }

    for (unsigned i = bottom_edge; i < height; i++) {
        for (unsigned j = 0; j < width; ++j) {
            dst[i * dst_stride + j] = (uint16_t)((edge_16(false, src_u16, (int)width, (int)height,
                                                          (int)src_stride, (int)i, (int)j) +
                                                  add_before_shift) >>
                                                 shift_var);
        }
    }
}

/* -----------------------------------------------------------------------
 * Scalar reference: x_convolution_16.
 * Mirrors integer_motion.c::x_convolution_16.
 * ----------------------------------------------------------------------- */
static void x_conv_16_scalar(const uint16_t *src, uint16_t *dst, unsigned width, unsigned height,
                             ptrdiff_t src_stride, ptrdiff_t dst_stride)
{
    const unsigned radius = filter_width / 2;
    const unsigned left_edge = vmaf_ceiln(radius, 1);
    const unsigned right_edge = vmaf_floorn(width - (filter_width - radius), 1);
    const unsigned shift_add_round = 32768;

    uint16_t *src_p = (uint16_t *)src + (left_edge - radius);
    for (unsigned i = 0; i < height; ++i) {
        for (unsigned j = 0; j < left_edge; j++) {
            dst[i * dst_stride + j] = (uint16_t)((edge_16(true, src, (int)width, (int)height,
                                                          (int)src_stride, (int)i, (int)j) +
                                                  shift_add_round) >>
                                                 16);
        }

        uint16_t *src_p1 = src_p;
        for (unsigned j = left_edge; j < right_edge; j++) {
            uint32_t accum = 0;
            uint16_t *src_p2 = src_p1;
            for (int k = 0; k < filter_width; ++k) {
                accum += filter[k] * (*src_p2);
                src_p2++;
            }
            src_p1++;
            dst[i * dst_stride + j] = (uint16_t)((accum + shift_add_round) >> 16);
        }

        for (unsigned j = right_edge; j < width; j++) {
            dst[i * dst_stride + j] = (uint16_t)((edge_16(true, src, (int)width, (int)height,
                                                          (int)src_stride, (int)i, (int)j) +
                                                  shift_add_round) >>
                                                 16);
        }

        src_p += src_stride;
    }
}

/* -----------------------------------------------------------------------
 * Scalar reference: sad_c.
 * Mirrors integer_motion.c::sad_c (static linkage; copy here).
 * ----------------------------------------------------------------------- */
static void sad_scalar(VmafPicture *pic_a, VmafPicture *pic_b, uint64_t *sad)
{
    *sad = 0;
    uint16_t *a = (uint16_t *)pic_a->data[0];
    uint16_t *b = (uint16_t *)pic_b->data[0];
    for (unsigned i = 0; i < pic_a->h[0]; i++) {
        uint32_t inner_sad = 0;
        for (unsigned j = 0; j < pic_a->w[0]; j++) {
            inner_sad += (uint32_t)abs((int)a[j] - (int)b[j]);
        }
        *sad += inner_sad;
        a += (pic_a->stride[0] / 2);
        b += (pic_b->stride[0] / 2);
    }
}

/* -----------------------------------------------------------------------
 * pipeline_8 tests: random, adversarial-positive, adversarial-negative
 * ----------------------------------------------------------------------- */
static char *check_pipeline_8(unsigned seed_val, const char *label)
{
    const ptrdiff_t stride8 = (ptrdiff_t)TEST_W;
    uint8_t *prev = (uint8_t *)simd_test_aligned_malloc(TEST_PIXELS, ALIGN_BYTES);
    uint8_t *cur = (uint8_t *)simd_test_aligned_malloc(TEST_PIXELS, ALIGN_BYTES);
    int32_t *y_scalar = (int32_t *)simd_test_aligned_malloc(sizeof(int32_t) * TEST_W, ALIGN_BYTES);
    int32_t *y_avx512 = (int32_t *)simd_test_aligned_malloc(sizeof(int32_t) * TEST_W, ALIGN_BYTES);

    if (!prev || !cur || !y_scalar || !y_avx512) {
        simd_test_aligned_free(prev);
        simd_test_aligned_free(cur);
        simd_test_aligned_free(y_scalar);
        simd_test_aligned_free(y_avx512);
        return "allocation failure (pipeline_8)";
    }

    uint32_t state = seed_val;
    for (unsigned i = 0; i < TEST_PIXELS; i++) {
        prev[i] = (uint8_t)(simd_test_xorshift32(&state) & 0xFF);
        cur[i] = (uint8_t)(simd_test_xorshift32(&state) & 0xFF);
    }

    const uint64_t sad_s = pipeline_8_scalar(prev, stride8, cur, stride8, y_scalar, TEST_W, TEST_H,
                                             8 /* bpc unused */);
    const uint64_t sad_v = motion_score_pipeline_8_avx512(prev, stride8, cur, stride8, y_avx512,
                                                          TEST_W, TEST_H, 8 /* bpc unused */);

    simd_test_aligned_free(prev);
    simd_test_aligned_free(cur);
    simd_test_aligned_free(y_scalar);
    simd_test_aligned_free(y_avx512);

    if (sad_s != sad_v) {
        (void)fprintf(stderr,
                      "pipeline_8 AVX-512 parity FAIL (%s, seed=0x%08x):"
                      " scalar=%llu avx512=%llu\n",
                      label, seed_val, (unsigned long long)sad_s, (unsigned long long)sad_v);
        return "motion_score_pipeline_8_avx512 diverges from scalar";
    }
    return NULL;
}

static char *test_pipeline_8_random(void)
{
    return check_pipeline_8(0xdeadbeef, "random");
}
static char *test_pipeline_8_bright_dis(void)
{
    return check_pipeline_8(0x12345678, "bright-dis");
}

/* -----------------------------------------------------------------------
 * pipeline_16 tests: bpc=10, bpc=12
 * ----------------------------------------------------------------------- */
static char *check_pipeline_16(unsigned bpc, unsigned seed_val, const char *label)
{
    const ptrdiff_t stride16 = (ptrdiff_t)TEST_W;
    uint16_t *prev =
        (uint16_t *)simd_test_aligned_malloc(sizeof(uint16_t) * TEST_PIXELS, ALIGN_BYTES);
    uint16_t *cur =
        (uint16_t *)simd_test_aligned_malloc(sizeof(uint16_t) * TEST_PIXELS, ALIGN_BYTES);
    int32_t *y_scalar = (int32_t *)simd_test_aligned_malloc(sizeof(int32_t) * TEST_W, ALIGN_BYTES);
    int32_t *y_avx512 = (int32_t *)simd_test_aligned_malloc(sizeof(int32_t) * TEST_W, ALIGN_BYTES);

    if (!prev || !cur || !y_scalar || !y_avx512) {
        simd_test_aligned_free(prev);
        simd_test_aligned_free(cur);
        simd_test_aligned_free(y_scalar);
        simd_test_aligned_free(y_avx512);
        return "allocation failure (pipeline_16)";
    }

    simd_test_fill_random_u16(prev, TEST_PIXELS, (uint16_t)((1u << bpc) - 1u), seed_val);
    simd_test_fill_random_u16(cur, TEST_PIXELS, (uint16_t)((1u << bpc) - 1u),
                              seed_val ^ 0xFFFFFFFFu);

    const ptrdiff_t byte_stride = stride16 * (ptrdiff_t)sizeof(uint16_t);

    const uint64_t sad_s =
        pipeline_16_scalar((const uint8_t *)prev, byte_stride, (const uint8_t *)cur, byte_stride,
                           y_scalar, TEST_W, TEST_H, bpc);
    const uint64_t sad_v =
        motion_score_pipeline_16_avx512((const uint8_t *)prev, byte_stride, (const uint8_t *)cur,
                                        byte_stride, y_avx512, TEST_W, TEST_H, bpc);

    simd_test_aligned_free(prev);
    simd_test_aligned_free(cur);
    simd_test_aligned_free(y_scalar);
    simd_test_aligned_free(y_avx512);

    if (sad_s != sad_v) {
        (void)fprintf(stderr,
                      "pipeline_16 AVX-512 parity FAIL (%s, bpc=%u, seed=0x%08x):"
                      " scalar=%llu avx512=%llu\n",
                      label, bpc, seed_val, (unsigned long long)sad_s, (unsigned long long)sad_v);
        return "motion_score_pipeline_16_avx512 diverges from scalar";
    }
    return NULL;
}

static char *test_pipeline_16_bpc10(void)
{
    return check_pipeline_16(10, 0xa5a5a5a5u, "bpc10");
}
static char *test_pipeline_16_bpc12(void)
{
    return check_pipeline_16(12, 0x0f0f0f0fu, "bpc12");
}
/* Adversarial: dis brighter than ref -> negative diffs -> tests srav_epi64 path */
static char *test_pipeline_16_neg_diff_bpc10(void)
{
    const unsigned bpc = 10;
    const ptrdiff_t stride16 = (ptrdiff_t)TEST_W;
    uint16_t *prev =
        (uint16_t *)simd_test_aligned_malloc(sizeof(uint16_t) * TEST_PIXELS, ALIGN_BYTES);
    uint16_t *cur =
        (uint16_t *)simd_test_aligned_malloc(sizeof(uint16_t) * TEST_PIXELS, ALIGN_BYTES);
    int32_t *y_scalar = (int32_t *)simd_test_aligned_malloc(sizeof(int32_t) * TEST_W, ALIGN_BYTES);
    int32_t *y_avx512 = (int32_t *)simd_test_aligned_malloc(sizeof(int32_t) * TEST_W, ALIGN_BYTES);

    if (!prev || !cur || !y_scalar || !y_avx512) {
        simd_test_aligned_free(prev);
        simd_test_aligned_free(cur);
        simd_test_aligned_free(y_scalar);
        simd_test_aligned_free(y_avx512);
        return "allocation failure (pipeline_16_neg)";
    }

    /* prev low, cur high — forces negative accum (same fixture as AVX2 test) */
    uint32_t rng = 0xa5a5a5a5u;
    for (unsigned i = 0; i < TEST_PIXELS; i++) {
        prev[i] = (uint16_t)(simd_test_xorshift32(&rng) & 0x3Fu);
        cur[i] = (uint16_t)(960u + (simd_test_xorshift32(&rng) & 0x3Fu));
    }

    const ptrdiff_t byte_stride = stride16 * (ptrdiff_t)sizeof(uint16_t);
    const uint64_t sad_s =
        pipeline_16_scalar((const uint8_t *)prev, byte_stride, (const uint8_t *)cur, byte_stride,
                           y_scalar, TEST_W, TEST_H, bpc);
    const uint64_t sad_v =
        motion_score_pipeline_16_avx512((const uint8_t *)prev, byte_stride, (const uint8_t *)cur,
                                        byte_stride, y_avx512, TEST_W, TEST_H, bpc);

    simd_test_aligned_free(prev);
    simd_test_aligned_free(cur);
    simd_test_aligned_free(y_scalar);
    simd_test_aligned_free(y_avx512);

    if (sad_s != sad_v) {
        (void)fprintf(stderr,
                      "pipeline_16 AVX-512 neg-diff FAIL (bpc=10): scalar=%llu avx512=%llu\n",
                      (unsigned long long)sad_s, (unsigned long long)sad_v);
        return "motion_score_pipeline_16_avx512 diverges from scalar on negative-diff fixture";
    }
    return NULL;
}

/* -----------------------------------------------------------------------
 * sad_avx512 tests.
 *
 * Two 16-bit pictures (vmaf_picture_alloc, YUV400P), sad_avx512 against
 * sad_scalar: random 10-bit samples, random 16-bit samples, and 16-bit
 * samples that differ by 65535 in alternating directions. The last two failed
 * while the vector loop took the difference in signed 16-bit lanes (65535 - 0
 * gave 1); T-SIMD-SAD-AVX512-INT16-DIFFERENCE-2026-10-05.
 * ----------------------------------------------------------------------- */
typedef enum { SAD_FILL_RANDOM, SAD_FILL_EXTREMES } SadFill;

static void fill_sad_pictures(VmafPicture *pic_a, VmafPicture *pic_b, uint16_t mask, SadFill fill)
{
    uint32_t state_a = 0xCAFEBABEu;
    uint32_t state_b = 0xDEADC0DEu;
    uint16_t *a = (uint16_t *)pic_a->data[0];
    uint16_t *b = (uint16_t *)pic_b->data[0];
    const ptrdiff_t a_stride_u16 = pic_a->stride[0] / 2;
    const ptrdiff_t b_stride_u16 = pic_b->stride[0] / 2;

    for (unsigned i = 0; i < TEST_H; i++) {
        for (unsigned j = 0; j < TEST_W; j++) {
            uint16_t va = (uint16_t)(simd_test_xorshift32(&state_a) & mask);
            uint16_t vb = (uint16_t)(simd_test_xorshift32(&state_b) & mask);
            if (fill == SAD_FILL_EXTREMES) {
                va = ((i + j) & 1u) ? mask : 0u;
                vb = (uint16_t)(mask - va);
            }
            a[i * a_stride_u16 + j] = va;
            b[i * b_stride_u16 + j] = vb;
        }
    }
}

static char *check_sad_avx512(unsigned bpc, SadFill fill, const char *label)
{
    VmafPicture pic_a;
    VmafPicture pic_b;
    memset(&pic_a, 0, sizeof(pic_a));
    memset(&pic_b, 0, sizeof(pic_b));

    /* vmaf_picture_alloc requires bpc in {8,10,12,16} */
    if (vmaf_picture_alloc(&pic_a, VMAF_PIX_FMT_YUV400P, bpc, TEST_W, TEST_H) != 0) {
        return "vmaf_picture_alloc failed for pic_a";
    }
    if (vmaf_picture_alloc(&pic_b, VMAF_PIX_FMT_YUV400P, bpc, TEST_W, TEST_H) != 0) {
        (void)vmaf_picture_unref(&pic_a);
        return "vmaf_picture_alloc failed for pic_b";
    }
    fill_sad_pictures(&pic_a, &pic_b, (uint16_t)((1u << bpc) - 1u), fill);

    uint64_t sad_s = 0;
    uint64_t sad_v = 0;
    sad_scalar(&pic_a, &pic_b, &sad_s);
    sad_avx512(&pic_a, &pic_b, &sad_v);

    const int unref_a = vmaf_picture_unref(&pic_a);
    const int unref_b = vmaf_picture_unref(&pic_b);
    if (unref_a != 0 || unref_b != 0) {
        return "vmaf_picture_unref failed";
    }
    if (sad_s != sad_v) {
        (void)fprintf(stderr, "sad_avx512 FAIL (%s): scalar=%llu avx512=%llu\n", label,
                      (unsigned long long)sad_s, (unsigned long long)sad_v);
        return "sad_avx512 diverges from scalar";
    }
    return NULL;
}

static char *test_sad_avx512(void)
{
    return check_sad_avx512(10, SAD_FILL_RANDOM, "bpc10 random");
}
static char *test_sad_avx512_16bit_random(void)
{
    return check_sad_avx512(16, SAD_FILL_RANDOM, "bpc16 random");
}
static char *test_sad_avx512_16bit_extremes(void)
{
    return check_sad_avx512(16, SAD_FILL_EXTREMES, "bpc16 0/65535");
}
/* -----------------------------------------------------------------------
 * y_convolution_8_avx512 test.
 * ----------------------------------------------------------------------- */
static char *test_y_conv_8_avx512(void)
{
    const ptrdiff_t src_stride = (ptrdiff_t)TEST_W;
    const ptrdiff_t dst_stride = (ptrdiff_t)TEST_W;

    uint8_t *src = (uint8_t *)simd_test_aligned_malloc(TEST_PIXELS, ALIGN_BYTES);
    uint16_t *dst_s =
        (uint16_t *)simd_test_aligned_malloc(sizeof(uint16_t) * TEST_PIXELS, ALIGN_BYTES);
    uint16_t *dst_v =
        (uint16_t *)simd_test_aligned_malloc(sizeof(uint16_t) * TEST_PIXELS, ALIGN_BYTES);

    if (!src || !dst_s || !dst_v) {
        simd_test_aligned_free(src);
        simd_test_aligned_free(dst_s);
        simd_test_aligned_free(dst_v);
        return "allocation failure (y_conv_8)";
    }

    uint32_t state = 0x11223344u;
    for (unsigned i = 0; i < TEST_PIXELS; i++) {
        src[i] = (uint8_t)(simd_test_xorshift32(&state) & 0xFFu);
    }

    y_conv_8_scalar(src, dst_s, TEST_W, TEST_H, src_stride, dst_stride, 8);
    y_convolution_8_avx512(src, dst_v, TEST_W, TEST_H, src_stride, dst_stride, 8);

    const size_t n_bytes = sizeof(uint16_t) * TEST_PIXELS;
    SIMD_BITEXACT_ASSERT_MEMCMP(dst_s, dst_v, n_bytes, "y_convolution_8_avx512");

    simd_test_aligned_free(src);
    simd_test_aligned_free(dst_s);
    simd_test_aligned_free(dst_v);
    return NULL;
}

/* -----------------------------------------------------------------------
 * y_convolution_16_avx512 test: bpc=10 and bpc=12.
 * ----------------------------------------------------------------------- */
static char *check_y_conv_16(unsigned bpc, uint32_t seed_val, const char *label)
{
    const ptrdiff_t src_stride = (ptrdiff_t)TEST_W;
    const ptrdiff_t dst_stride = (ptrdiff_t)TEST_W;

    uint16_t *src =
        (uint16_t *)simd_test_aligned_malloc(sizeof(uint16_t) * TEST_PIXELS, ALIGN_BYTES);
    uint16_t *dst_s =
        (uint16_t *)simd_test_aligned_malloc(sizeof(uint16_t) * TEST_PIXELS, ALIGN_BYTES);
    uint16_t *dst_v =
        (uint16_t *)simd_test_aligned_malloc(sizeof(uint16_t) * TEST_PIXELS, ALIGN_BYTES);

    if (!src || !dst_s || !dst_v) {
        simd_test_aligned_free(src);
        simd_test_aligned_free(dst_s);
        simd_test_aligned_free(dst_v);
        return "allocation failure (y_conv_16)";
    }

    simd_test_fill_random_u16(src, TEST_PIXELS, (uint16_t)((1u << bpc) - 1u), seed_val);
    memset(dst_s, 0, sizeof(uint16_t) * TEST_PIXELS);
    memset(dst_v, 0, sizeof(uint16_t) * TEST_PIXELS);

    y_conv_16_scalar(src, dst_s, TEST_W, TEST_H, src_stride, dst_stride, bpc);
    y_convolution_16_avx512(src, dst_v, TEST_W, TEST_H, src_stride, dst_stride, bpc);

    const size_t n_bytes = sizeof(uint16_t) * TEST_PIXELS;
    if (memcmp(dst_s, dst_v, n_bytes) != 0) {
        const uint16_t *ps = dst_s;
        const uint16_t *pv = dst_v;
        size_t idx = 0;
        while (idx < TEST_PIXELS && ps[idx] == pv[idx]) {
            idx++;
        }
        (void)fprintf(stderr,
                      "y_convolution_16_avx512 FAIL (%s, bpc=%u): "
                      "first diverging element at index %zu "
                      "(scalar=%u avx512=%u)\n",
                      label, bpc, idx, (unsigned)ps[idx], (unsigned)pv[idx]);
        simd_test_aligned_free(src);
        simd_test_aligned_free(dst_s);
        simd_test_aligned_free(dst_v);
        return "y_convolution_16_avx512 diverges from scalar";
    }

    simd_test_aligned_free(src);
    simd_test_aligned_free(dst_s);
    simd_test_aligned_free(dst_v);
    return NULL;
}

static char *test_y_conv_16_bpc10(void)
{
    return check_y_conv_16(10, 0x55aa55aau, "bpc10");
}
static char *test_y_conv_16_bpc12(void)
{
    return check_y_conv_16(12, 0xbeefcafeu, "bpc12");
}

/* -----------------------------------------------------------------------
 * x_convolution_16_avx512 test.
 * ----------------------------------------------------------------------- */
static char *test_x_conv_16_avx512(void)
{
    const ptrdiff_t src_stride = (ptrdiff_t)TEST_W;
    const ptrdiff_t dst_stride = (ptrdiff_t)TEST_W;

    uint16_t *src =
        (uint16_t *)simd_test_aligned_malloc(sizeof(uint16_t) * TEST_PIXELS, ALIGN_BYTES);
    uint16_t *dst_s =
        (uint16_t *)simd_test_aligned_malloc(sizeof(uint16_t) * TEST_PIXELS, ALIGN_BYTES);
    uint16_t *dst_v =
        (uint16_t *)simd_test_aligned_malloc(sizeof(uint16_t) * TEST_PIXELS, ALIGN_BYTES);

    if (!src || !dst_s || !dst_v) {
        simd_test_aligned_free(src);
        simd_test_aligned_free(dst_s);
        simd_test_aligned_free(dst_v);
        return "allocation failure (x_conv_16)";
    }

    /* Use 16-bit full range (uint16_max) to stress the mulhi/mullo path */
    simd_test_fill_random_u16(src, TEST_PIXELS, 0xFFFFu, 0xFACEFACEu);
    memset(dst_s, 0, sizeof(uint16_t) * TEST_PIXELS);
    memset(dst_v, 0, sizeof(uint16_t) * TEST_PIXELS);

    x_conv_16_scalar(src, dst_s, TEST_W, TEST_H, src_stride, dst_stride);
    x_convolution_16_avx512(src, dst_v, TEST_W, TEST_H, src_stride, dst_stride);

    const size_t n_bytes = sizeof(uint16_t) * TEST_PIXELS;
    if (memcmp(dst_s, dst_v, n_bytes) != 0) {
        const uint16_t *ps = dst_s;
        const uint16_t *pv = dst_v;
        size_t idx = 0;
        while (idx < TEST_PIXELS && ps[idx] == pv[idx]) {
            idx++;
        }
        (void)fprintf(stderr,
                      "x_convolution_16_avx512 FAIL: "
                      "first diverging element at index %zu "
                      "(scalar=%u avx512=%u)\n",
                      idx, (unsigned)ps[idx], (unsigned)pv[idx]);
        simd_test_aligned_free(src);
        simd_test_aligned_free(dst_s);
        simd_test_aligned_free(dst_v);
        return "x_convolution_16_avx512 diverges from scalar";
    }

    simd_test_aligned_free(src);
    simd_test_aligned_free(dst_s);
    simd_test_aligned_free(dst_v);
    return NULL;
}

#endif /* ARCH_X86 */

/* -----------------------------------------------------------------------
 * 16-bit-lane fast-path boundary tests (upstream 300d98af79af).
 *
 * Test pictures of six kinds: kind 0: independent random pictures (large
 * differences); kind 1: the second picture is the first plus a little noise,
 * as consecutive frames are; kinds 2..5: constant differences of D - 1, D,
 * -D and -(D + 1) in the rows of every other band of eight, with
 * D = 2^(bpc - 1), where the first filter output y = d * 2^(16 - bpc) is just
 * inside or outside int16, and noise in the other rows. Kinds 3 and 4 pin the
 * overflow fallback: a row whose y leaves int16 must take the 64 bit code and
 * still match the scalar reference. The width list walks the fast path's
 * lower bound (64) and the odd tails around it.
 * ----------------------------------------------------------------------- */
#define BOUND_MAX_W 130u
#define BOUND_MAX_H 20u

static void fill_motion_pair(int kind, unsigned bpc, uint16_t *prev, uint16_t *cur, unsigned w,
                             unsigned h, uint32_t seed)
{
    uint32_t state = seed;
    const int maxv = (1 << bpc) - 1;
    const int D = 1 << (bpc - 1);
    const int diffs[4] = {D - 1, D, -D, -(D + 1)};
    for (unsigned r = 0; r < h; r++)
        for (unsigned c = 0; c < w; c++) {
            int p = (int)(simd_test_xorshift32(&state) & (uint32_t)maxv);
            int q;
            if (kind == 0) {
                q = (int)(simd_test_xorshift32(&state) & (uint32_t)maxv);
            } else if (kind == 1 || ((r / 8) & 1)) {
                q = p + (int)(simd_test_xorshift32(&state) % 13u) - 6;
                q = q < 0 ? 0 : q > maxv ? maxv : q;
            } else {
                const int d = diffs[kind - 2];
                /* d = prev - cur */
                if (d >= 0) {
                    q = 100 > maxv ? maxv : 100;
                    p = q + d;
                } else {
                    p = 100 > maxv ? maxv : 100;
                    q = p - d;
                }
                if (p > maxv)
                    p = maxv;
                if (q > maxv)
                    q = maxv;
            }
            prev[r * w + c] = (uint16_t)p;
            cur[r * w + c] = (uint16_t)q;
        }
}

static const unsigned bound_sizes[][2] = {
    {32u, 12u}, {64u, 12u}, {66u, 8u}, {97u, 20u}, {130u, 9u}, {80u, 12u},
};

/* Run one kind/size/bpc case of the pipeline-16 boundary matrix: allocate,
 * fill, run the scalar and both SIMD pipelines, free on every path. Returns
 * NULL when all three agree, else the failure message. */
static char *check_pipeline_16_case(unsigned w, unsigned h, unsigned bpc, int kind, uint32_t seed)
{
    uint16_t *prev = (uint16_t *)simd_test_aligned_malloc(
        sizeof(uint16_t) * BOUND_MAX_W * BOUND_MAX_H, ALIGN_BYTES);
    uint16_t *cur = (uint16_t *)simd_test_aligned_malloc(
        sizeof(uint16_t) * BOUND_MAX_W * BOUND_MAX_H, ALIGN_BYTES);
    int32_t *y_scalar =
        (int32_t *)simd_test_aligned_malloc(sizeof(int32_t) * BOUND_MAX_W, ALIGN_BYTES);
    int32_t *y_v512 =
        (int32_t *)simd_test_aligned_malloc(sizeof(int32_t) * BOUND_MAX_W, ALIGN_BYTES);
    int32_t *y_v2 = (int32_t *)simd_test_aligned_malloc(sizeof(int32_t) * BOUND_MAX_W, ALIGN_BYTES);
    if (!prev || !cur || !y_scalar || !y_v512 || !y_v2) {
        simd_test_aligned_free(prev);
        simd_test_aligned_free(cur);
        simd_test_aligned_free(y_scalar);
        simd_test_aligned_free(y_v512);
        simd_test_aligned_free(y_v2);
        return "allocation failure (pipeline_16 kinds)";
    }
    fill_motion_pair((unsigned)kind, bpc, prev, cur, w, h, seed);
    const uint64_t sad_s = pipeline_16_scalar((const uint8_t *)prev,
                                              (ptrdiff_t)w * sizeof(uint16_t), (const uint8_t *)cur,
                                              (ptrdiff_t)w * sizeof(uint16_t), y_scalar, w, h, bpc);
    const uint64_t sad_512 = motion_score_pipeline_16_avx512(
        (const uint8_t *)prev, (ptrdiff_t)w * sizeof(uint16_t), (const uint8_t *)cur,
        (ptrdiff_t)w * sizeof(uint16_t), y_v512, w, h, bpc);
    const uint64_t sad_2 = motion_score_pipeline_16_avx2(
        (const uint8_t *)prev, (ptrdiff_t)w * sizeof(uint16_t), (const uint8_t *)cur,
        (ptrdiff_t)w * sizeof(uint16_t), y_v2, w, h, bpc);
    const bool same = sad_s == sad_512 && sad_s == sad_2;
    int written = -1;
    if (!same)
        written = fprintf(stderr, "%ux%u @%ubpc kind %d: scalar %" PRIu64 ", avx512 %" PRIu64
                          ", avx2 %" PRIu64 "\n",
                          w, h, bpc, kind, sad_s, sad_512, sad_2);
    simd_test_aligned_free(prev);
    simd_test_aligned_free(cur);
    simd_test_aligned_free(y_scalar);
    simd_test_aligned_free(y_v512);
    simd_test_aligned_free(y_v2);
    if (same)
        return NULL;
    if (written < 0)
        return "motion 16-bit pipeline diverges (diagnostic write failed)";
    return "motion 16-bit pipeline diverges from scalar on the fast-path boundary cases";
}

static char *check_pipeline_16_kinds(unsigned seed_val, const char *label)
{
    (void)label;
    static const unsigned bpcs[] = {10u, 12u, 14u};
    for (unsigned bpc_i = 0; bpc_i < 3u; bpc_i++) {
        const unsigned bpc = bpcs[bpc_i];
        for (int kind = 0; kind < 6; kind++) {
            for (size_t s = 0; s < sizeof(bound_sizes) / sizeof(bound_sizes[0]); s++) {
                const unsigned w = bound_sizes[s][0], h = bound_sizes[s][1];
                char *fail =
                    check_pipeline_16_case(w, h, bpc, kind, seed_val + (uint32_t)kind * 7919u);
                if (fail)
                    return fail;
            }
        }
    }
    return NULL;
}

/* Run one kind/size case of the pipeline-8 boundary matrix: allocate, fill,
 * run the scalar and both SIMD pipelines, free on every path. Returns NULL
 * when all three agree, else the failure message. */
static char *check_pipeline_8_case(unsigned w, unsigned h, int kind, uint32_t seed)
{
    uint16_t *wprev = (uint16_t *)simd_test_aligned_malloc(
        sizeof(uint16_t) * BOUND_MAX_W * BOUND_MAX_H, ALIGN_BYTES);
    uint16_t *wcur = (uint16_t *)simd_test_aligned_malloc(
        sizeof(uint16_t) * BOUND_MAX_W * BOUND_MAX_H, ALIGN_BYTES);
    uint8_t *prev = (uint8_t *)simd_test_aligned_malloc(BOUND_MAX_W * BOUND_MAX_H, ALIGN_BYTES);
    uint8_t *cur = (uint8_t *)simd_test_aligned_malloc(BOUND_MAX_W * BOUND_MAX_H, ALIGN_BYTES);
    int32_t *y_scalar =
        (int32_t *)simd_test_aligned_malloc(sizeof(int32_t) * BOUND_MAX_W, ALIGN_BYTES);
    int32_t *y_v512 =
        (int32_t *)simd_test_aligned_malloc(sizeof(int32_t) * BOUND_MAX_W, ALIGN_BYTES);
    int32_t *y_v2 = (int32_t *)simd_test_aligned_malloc(sizeof(int32_t) * BOUND_MAX_W, ALIGN_BYTES);
    if (!wprev || !wcur || !prev || !cur || !y_scalar || !y_v512 || !y_v2) {
        simd_test_aligned_free(wprev);
        simd_test_aligned_free(wcur);
        simd_test_aligned_free(prev);
        simd_test_aligned_free(cur);
        simd_test_aligned_free(y_scalar);
        simd_test_aligned_free(y_v512);
        simd_test_aligned_free(y_v2);
        return "allocation failure (pipeline_8 kinds)";
    }
    fill_motion_pair((unsigned)kind, 8, wprev, wcur, w, h, seed);
    for (unsigned n = 0; n < w * h; n++) {
        prev[n] = (uint8_t)wprev[n];
        cur[n] = (uint8_t)wcur[n];
    }
    const uint64_t sad_s = pipeline_8_scalar(prev, w, cur, w, y_scalar, w, h, 8);
    const uint64_t sad_512 = motion_score_pipeline_8_avx512(prev, w, cur, w, y_v512, w, h, 8);
    const uint64_t sad_2 = motion_score_pipeline_8_avx2(prev, w, cur, w, y_v2, w, h, 8);
    const bool same = sad_s == sad_512 && sad_s == sad_2;
    int written = -1;
    if (!same)
        written = fprintf(stderr, "%ux%u 8bpc kind %d: scalar %" PRIu64 ", avx512 %" PRIu64
                          ", avx2 %" PRIu64 "\n",
                          w, h, kind, sad_s, sad_512, sad_2);
    simd_test_aligned_free(wprev);
    simd_test_aligned_free(wcur);
    simd_test_aligned_free(prev);
    simd_test_aligned_free(cur);
    simd_test_aligned_free(y_scalar);
    simd_test_aligned_free(y_v512);
    simd_test_aligned_free(y_v2);
    if (same)
        return NULL;
    if (written < 0)
        return "motion 8-bit pipeline diverges (diagnostic write failed)";
    return "motion 8-bit pipeline diverges from scalar on the fast-path boundary cases";
}

static char *check_pipeline_8_kinds(unsigned seed_val, const char *label)
{
    (void)label;
    for (int kind = 0; kind < 6; kind++) {
        for (size_t s = 0; s < sizeof(bound_sizes) / sizeof(bound_sizes[0]); s++) {
            const unsigned w = bound_sizes[s][0], h = bound_sizes[s][1];
            char *fail = check_pipeline_8_case(w, h, kind, seed_val + (uint32_t)kind * 7919u);
            if (fail)
                return fail;
        }
    }
    return NULL;
}

static char *test_pipeline_16_boundary_kinds(void)
{
    return check_pipeline_16_kinds(0x0a5f00d, "16-bit fast-path boundary");
}

static char *test_pipeline_8_boundary_kinds(void)
{
    return check_pipeline_8_kinds(0x0b6e11e, "8-bit fast-path boundary");
}

/* -----------------------------------------------------------------------
 * Test runner.
 * ----------------------------------------------------------------------- */
char *run_tests(void)
{
#if ARCH_X86
    if (!simd_test_have_avx512()) {
        return NULL; /* SKIP on hosts without AVX-512 */
    }
    static const MuTest tests[] = {
        MU_TEST(test_pipeline_8_random),
        MU_TEST(test_pipeline_8_bright_dis),
        MU_TEST(test_pipeline_16_bpc10),
        MU_TEST(test_pipeline_16_bpc12),
        MU_TEST(test_pipeline_16_neg_diff_bpc10),
        MU_TEST(test_pipeline_16_boundary_kinds),
        MU_TEST(test_pipeline_8_boundary_kinds),
        MU_TEST(test_sad_avx512),
        MU_TEST(test_sad_avx512_16bit_random),
        MU_TEST(test_sad_avx512_16bit_extremes),
        MU_TEST(test_y_conv_8_avx512),
        MU_TEST(test_y_conv_16_bpc10),
        MU_TEST(test_y_conv_16_bpc12),
        MU_TEST(test_x_conv_16_avx512),
    };
    return mu_run_table(tests, MU_TABLE_LEN(tests));
#else
    (void)fprintf(stderr, "skipping: non-x86 arch\n");
#endif
    return NULL;
}

/* NOLINTEND(modernize-use-nullptr) */
