/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/**
 *
 *  Copyright 2016-2023 Netflix, Inc.
 *  Copyright 2021 NVIDIA Corporation.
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

#include <errno.h>

#include "test.h"

#include "libvmaf/libvmaf_cuda.h"
#include "libvmaf/libvmaf.h"
#include "libvmaf/model.h"
#include "libvmaf_priv.h"
#include "vmafx/frame_import_hooks.h"
#include "vmafx/engine.h"

/* NOLINTBEGIN(modernize-use-nullptr): C translation unit. The fork builds C as
 * C23, where clang-tidy also proposes the `nullptr` keyword, but MSVC's
 * documented /std:clatest C23 feature set does not include `nullptr` while the
 * required Windows build compiles this TU with cl.exe, and this test mirrors
 * the C spelling of the surface it exercises. ADR-1138. */

static bool cuda_unavailable(int err)
{
    return err == -ENOSYS || err == -ENODEV;
}

static char *test_cuda_skip_requires_missing_runtime_or_device(void)
{
    mu_assert("runtime absent", cuda_unavailable(-ENOSYS));
    mu_assert("device absent", cuda_unavailable(-ENODEV));
    mu_assert("allocation failure is not a skip", !cuda_unavailable(-ENOMEM));
    mu_assert("runtime errors are not skips", !cuda_unavailable(-EIO) && !cuda_unavailable(0));
    return NULL;
}

static char *close_cuda_context(VmafContext *vmaf, VmafCudaState *state)
{
    const int closed = vmaf_close(vmaf);
    const int released = vmaf_cuda_state_free(state);
    mu_assert("close", !closed);
    mu_assert("release CUDA", !released);
    return NULL;
}

static char *init_cuda_threads(VmafContext **out_vmaf, VmafCudaState **out_cu_state,
                               unsigned threads)
{
    *out_vmaf = NULL;
    *out_cu_state = NULL;

    VmafConfiguration vmaf_cfg = {.n_threads = threads};
    VmafContext *vmaf = NULL;
    int err = vmaf_init(&vmaf, vmaf_cfg);
    mu_assert("problem during vmaf_init", !err && vmaf);

    VmafCudaState *cu_state = NULL;
    VmafCudaConfiguration cuda_cfg = {0};
    err = vmaf_cuda_state_init(&cu_state, cuda_cfg);
    if (err || !cu_state) {
        mu_assert("close after CUDA init failure", !vmaf_close(vmaf));
        mu_assert("unexpected CUDA initialization failure", cuda_unavailable(err) && !cu_state);
        mu_skipped = 1;
        (void)fprintf(stderr, "[skip: no CUDA runtime or device] ");
        return NULL;
    }
    err = vmaf_cuda_import_state(vmaf, cu_state);
    if (err) {
        mu_assert_msg(close_cuda_context(vmaf, cu_state));
        return "problem during vmaf_cuda_import_state";
    }

    *out_vmaf = vmaf;
    *out_cu_state = cu_state;
    return NULL;
}

static char *init_cuda_context(VmafContext **out_vmaf, VmafCudaState **out_cu_state)
{
    return init_cuda_threads(out_vmaf, out_cu_state, 0);
}

static char *feed_allocated_frames(VmafContext *vmaf)
{
    for (unsigned i = 0; i < 10; i++) {
        VmafPicture ref;
        VmafPicture dist;
        int err = vmaf_picture_alloc(&ref, VMAF_PIX_FMT_YUV420P, 8, 1920, 1080);
        mu_assert("problem during vmaf_picture_alloc", !err);
        err = vmaf_picture_alloc(&dist, VMAF_PIX_FMT_YUV420P, 8, 1920, 1080);
        mu_assert("problem during vmaf_picture_alloc", !err);
        err = vmaf_read_pictures(vmaf, &ref, &dist, i);
        mu_assert("problem during vmaf_read_pictures", !err);
    }
    return NULL;
}

static char *test_cuda_no_init(void)
{
    VmafConfiguration vmaf_cfg = {0};
    VmafContext *vmaf = NULL;
    int err = vmaf_init(&vmaf, vmaf_cfg);
    mu_assert("problem during vmaf_init", !err && vmaf);

    VmafModelConfig model_cfg = {0};
    VmafModel *model = NULL;
    err = vmaf_model_load(&model, &model_cfg, "vmaf_v0.6.1");
    mu_assert("problem during vmaf_model_load", !err && model);

    err = vmaf_use_features_from_model(vmaf, model);
    mu_assert("problem during vmaf_use_features_from_model", !err);

    mu_assert_msg(feed_allocated_frames(vmaf));

    err = vmaf_read_pictures(vmaf, NULL, NULL, 0);
    mu_assert("problem during vmaf_read_pictures", !err);

    err = vmaf_close(vmaf);
    mu_assert("problem during vmaf_close", !err);

    vmaf_model_destroy(model);
    return NULL;
}

static char *test_cuda_picture_preallocation_method_none(void)
{
    VmafContext *vmaf = NULL;
    VmafCudaState *cu_state = NULL;
    mu_assert_msg(init_cuda_context(&vmaf, &cu_state));
    if (!vmaf)
        return NULL;

    VmafModelConfig model_cfg = {0};
    VmafModel *model = NULL;
    int err = vmaf_model_load(&model, &model_cfg, "vmaf_v0.6.1");
    mu_assert("problem during vmaf_model_load", !err && model);

    err = vmaf_use_features_from_model(vmaf, model);
    mu_assert("problem during vmaf_use_features_from_model", !err);

    mu_assert_msg(feed_allocated_frames(vmaf));

    err = vmaf_read_pictures(vmaf, NULL, NULL, 0);
    mu_assert("problem during vmaf_read_pictures", !err);

    err = vmaf_close(vmaf);
    mu_assert("problem during vmaf_close", !err);

    err = vmaf_cuda_state_free(cu_state);
    mu_assert("problem during vmaf_cuda_state_free", !err);
    vmaf_model_destroy(model);

    return NULL;
}

/* Push ten preallocated frame pairs through `vmaf`. Split out so the driver
 * below stays inside the 60-line function budget. */
static char *feed_preallocated_frames(VmafContext *vmaf)
{
    for (unsigned i = 0; i < 10; i++) {
        VmafPicture ref;
        VmafPicture dist;
        int err = vmaf_cuda_fetch_preallocated_picture(vmaf, &ref);
        mu_assert("problem during vmaf_cuda_fetch_preallocated_picture", !err);
        err = vmaf_cuda_fetch_preallocated_picture(vmaf, &dist);
        mu_assert("problem during vmaf_cuda_fetch_preallocated_picture", !err);
        err = vmaf_read_pictures(vmaf, &ref, &dist, i);
        mu_assert("problem during vmaf_read_pictures", !err);
    }
    return NULL;
}

static char *init_preallocated_vmaf(VmafContext **out_vmaf, VmafCudaState **out_cu_state,
                                    enum VmafCudaPicturePreallocationMethod method)
{
    VmafContext *vmaf = NULL;
    VmafCudaState *cu_state = NULL;
    mu_assert_msg(init_cuda_context(&vmaf, &cu_state));
    if (!vmaf) {
        *out_vmaf = NULL;
        *out_cu_state = NULL;
        return NULL;
    }

    VmafCudaPictureConfiguration cuda_pic_cfg = {
        .pic_params =
            {
                .w = 1920,
                .h = 1080,
                .bpc = 8,
                .pix_fmt = VMAF_PIX_FMT_YUV420P,
            },
        .pic_prealloc_method = method,
    };

    int err = vmaf_cuda_preallocate_pictures(vmaf, cuda_pic_cfg);
    mu_assert("problem during vmaf_cuda_preallocate_pictures", !err);

    *out_vmaf = vmaf;
    *out_cu_state = cu_state;
    return NULL;
}

/* Drive one preallocation method end to end: import a CUDA state, preallocate
 * a 1920x1080 8-bit YUV420P pool with `method`, register the reference model's
 * features, push ten frame pairs through it and tear everything down. The
 * three per-method cases below differ only in `method`, so they share this
 * body rather than each carrying a copy of it. On a machine without a CUDA
 * device the run reports the skip and returns without asserting. */
static char *run_preallocation_method(enum VmafCudaPicturePreallocationMethod method)
{
    VmafContext *vmaf = NULL;
    VmafCudaState *cu_state = NULL;
    mu_assert_msg(init_preallocated_vmaf(&vmaf, &cu_state, method));
    if (!vmaf)
        return NULL;

    VmafModelConfig model_cfg = {0};
    VmafModel *model = NULL;
    int err = vmaf_model_load(&model, &model_cfg, "vmaf_v0.6.1");
    mu_assert("problem during vmaf_model_load", !err && model);

    err = vmaf_use_features_from_model(vmaf, model);
    mu_assert("problem during vmaf_use_features_from_model", !err);

    mu_assert_msg(feed_preallocated_frames(vmaf));

    err = vmaf_read_pictures(vmaf, NULL, NULL, 0);
    mu_assert("problem during vmaf_read_pictures", !err);

    err = vmaf_close(vmaf);
    mu_assert("problem during vmaf_close", !err);

    err = vmaf_cuda_state_free(cu_state);
    mu_assert("problem during vmaf_cuda_state_free", !err);
    vmaf_model_destroy(model);

    return NULL;
}

static char *test_cuda_picture_preallocation_method_host(void)
{
    return run_preallocation_method(VMAF_CUDA_PICTURE_PREALLOCATION_METHOD_HOST);
}

static char *test_cuda_picture_preallocation_method_host_pinned(void)
{
    return run_preallocation_method(VMAF_CUDA_PICTURE_PREALLOCATION_METHOD_HOST_PINNED);
}

static char *test_cuda_picture_preallocation_method_device(void)
{
    return run_preallocation_method(VMAF_CUDA_PICTURE_PREALLOCATION_METHOD_DEVICE);
}

static char *test_cuda_cli_preallocate_pinned_pool(void)
{
    VmafContext *vmaf = NULL;
    VmafCudaState *cu_state = NULL;
    mu_assert_msg(init_cuda_context(&vmaf, &cu_state));
    if (!vmaf)
        return NULL;

    VmafPictureConfiguration pic_cfg = {
        .pic_params =
            {
                .w = 1920,
                .h = 1080,
                .bpc = 8,
                .pix_fmt = VMAF_PIX_FMT_YUV420P,
            },
        .pic_cnt = 6,
    };
    int err = vmaf_preallocate_pictures(vmaf, pic_cfg);
    mu_assert("problem during vmaf_preallocate_pictures", !err);

    VmafPicture pic;
    err = vmaf_fetch_preallocated_picture(vmaf, &pic);
    mu_assert("problem during vmaf_fetch_preallocated_picture", !err);
    mu_assert("pic.data[0] should not be null", pic.data[0]);

    err = vmaf_picture_unref(&pic);
    mu_assert("problem during vmaf_picture_unref", !err);

    err = vmaf_close(vmaf);
    mu_assert("problem during vmaf_close", !err);

    err = vmaf_cuda_state_free(cu_state);
    mu_assert("problem during vmaf_cuda_state_free", !err);

    return NULL;
}

#ifdef HAVE_ZIMG
/* The HDR model needs its conversion target and colorimetry before the 10-bit
 * frames are uploaded into the 16-bit pool. */
static char *load_hdr_vmaf_model(VmafContext *vmaf, VmafModel **model)
{
    VmafModelConfig model_cfg = {0};
    int err = vmaf_model_load_from_path(
        model, &model_cfg, JSON_MODEL_PATH "hdr_vmaf_v1.1.8/hdr_vmaf_v1.1.8_3d0h.json");
    mu_assert("problem during HDR model load", !err && *model);
    err = vmaf_use_features_from_model(vmaf, *model);
    mu_assert("problem during vmaf_use_features_from_model", !err);

    const VmafColor pq = {
        .range = VMAF_COLOR_RANGE_LIMITED,
        .primaries = VMAF_COLOR_PRIMARIES_BT2020,
        .trc = VMAF_COLOR_TRC_SMPTE2084,
        .matrix = VMAF_COLOR_MATRIX_BT2020_NCL,
    };
    err = vmaf_set_input_colorimetry(vmaf, &pq, &pq);
    mu_assert("problem during vmaf_set_input_colorimetry", !err);
    return NULL;
}

/* Feeds two 10-bit pairs, flushes and checks the pooled HDR score. */
static char *score_ten_bit_pairs(VmafContext *vmaf, VmafModel *model)
{
    int err = 0;
    for (unsigned i = 0; i < 2; i++) {
        VmafPicture ref;
        VmafPicture dist;
        err = vmaf_picture_alloc(&ref, VMAF_PIX_FMT_YUV420P, 10, 320, 180);
        mu_assert("problem during vmaf_picture_alloc(ref)", !err);
        err = vmaf_picture_alloc(&dist, VMAF_PIX_FMT_YUV420P, 10, 320, 180);
        mu_assert("problem during vmaf_picture_alloc(dist)", !err);
        err = vmaf_read_pictures(vmaf, &ref, &dist, i);
        mu_assert("10-bit input should convert into the 16-bit pool", !err);
    }

    err = vmaf_read_pictures(vmaf, NULL, NULL, 0);
    mu_assert("problem during vmaf_read_pictures flush", !err);

    double score = 0;
    err = vmaf_score_pooled(vmaf, model, VMAF_POOL_METHOD_MEAN, &score, 0, 1);
    mu_assert("problem during vmaf_score_pooled", !err);
    mu_assert("HDR score should be finite and non-negative", score >= 0 && score <= 100);
    return NULL;
}

/* Provenance reports what the caller submitted, not the pool or the conversion
 * target. */
static char *check_submitted_format(const VmafContext *vmaf)
{
    VmafEngineRunInfo run = {0};
    int err = vmaf_engine_run_info(vmaf, &run);
    mu_assert("problem during vmaf_engine_run_info", !err);
    mu_assert("provenance should report the submitted 320x180 10-bit input",
              run.w == 320 && run.h == 180 && run.bpc == 10 && run.pix_fmt == VMAF_PIX_FMT_YUV420P);
    return NULL;
}

/* A conversion_target model converts a 10-bit host input to a 16-bit target.
 * The CUDA pool describes the target, not the input: the frames are checked
 * against it after the conversion. This is the HDR-VMAF host-convert/upload
 * path. */
static char *test_cuda_pool_may_match_conversion_target(void)
{
    VmafContext *vmaf = NULL;
    VmafCudaState *cu_state = NULL;
    mu_assert_msg(init_cuda_context(&vmaf, &cu_state));
    if (!vmaf)
        return NULL;

    VmafCudaPictureConfiguration pic_cfg = {
        .pic_params =
            {
                .w = 1920,
                .h = 1080,
                .bpc = 16,
                .pix_fmt = VMAF_PIX_FMT_YUV420P,
            },
        .pic_prealloc_method = VMAF_CUDA_PICTURE_PREALLOCATION_METHOD_HOST,
    };
    int err = vmaf_cuda_preallocate_pictures(vmaf, pic_cfg);
    mu_assert("problem during vmaf_cuda_preallocate_pictures", !err);

    VmafModel *model = NULL;
    mu_assert_msg(load_hdr_vmaf_model(vmaf, &model));

    mu_assert_msg(score_ten_bit_pairs(vmaf, model));
    mu_assert_msg(check_submitted_format(vmaf));

    err = vmaf_close(vmaf);
    mu_assert("problem during vmaf_close", !err);

    err = vmaf_cuda_state_free(cu_state);
    mu_assert("problem during vmaf_cuda_state_free", !err);
    vmaf_model_destroy(model);
    return NULL;
}
#endif

static int submit_small_pair(VmafContext *vmaf)
{
    VmafPicture ref;
    VmafPicture dist;
    int err = vmaf_picture_alloc(&ref, VMAF_PIX_FMT_YUV420P, 8, 320, 180);
    if (err)
        return err;
    err = vmaf_picture_alloc(&dist, VMAF_PIX_FMT_YUV420P, 8, 320, 180);
    if (err) {
        (void)vmaf_picture_unref(&ref);
        return err;
    }
    return vmaf_read_pictures(vmaf, &ref, &dist, 0);
}

static char *test_explicit_ring_failure_preserves_auto_allocation(void)
{
    VmafContext *vmaf = NULL;
    VmafCudaState *cu_state = NULL;
    mu_assert_msg(init_cuda_context(&vmaf, &cu_state));
    if (!vmaf)
        return NULL;
    const VmafCudaPictureConfiguration cfg = {
        .pic_params = {.w = 640, .h = 360, .bpc = 8, .pix_fmt = VMAF_PIX_FMT_YUV420P},
        .pic_prealloc_method = VMAF_CUDA_PICTURE_PREALLOCATION_METHOD_DEVICE,
    };
    vmafx_test_set_switches(VMAFX_TEST_FAIL_RING_ALLOC);
    const int err = vmaf_cuda_preallocate_pictures(vmaf, cfg);
    vmafx_test_set_switches(0);
    const int submit = submit_small_pair(vmaf);
    const int replace = vmaf_cuda_preallocate_pictures(vmaf, cfg);
    mu_assert_msg(close_cuda_context(vmaf, cu_state));
    mu_assert("explicit preallocation failed", err == -ENOMEM);
    mu_assert("failed ring cannot reserve geometry", !submit);
    mu_assert("retry built an automatic ring", replace == -EBUSY);
    return NULL;
}

static char *test_ring_fetch_failure_stops_upload(void)
{
    VmafContext *vmaf = NULL;
    VmafCudaState *cu_state = NULL;
    mu_assert_msg(init_cuda_context(&vmaf, &cu_state));
    if (!vmaf)
        return NULL;
    if (vmaf_use_feature(vmaf, "psnr_cuda", NULL)) {
        mu_assert_msg(close_cuda_context(vmaf, cu_state));
        return "register CUDA PSNR";
    }
    vmafx_test_set_switches(VMAFX_TEST_FAIL_RING_FETCH);
    const int err = submit_small_pair(vmaf);
    vmafx_test_set_switches(0);
    mu_assert_msg(close_cuda_context(vmaf, cu_state));
    mu_assert("failed fetch stops upload", err == -EIO);
    return NULL;
}

static char *check_pinned_event_cleanup(unsigned failure)
{
    VmafContext *vmaf = NULL;
    VmafCudaState *cu_state = NULL;
    mu_assert_msg(init_cuda_threads(&vmaf, &cu_state, 2));
    if (!vmaf)
        return NULL;
    vmafx_test_set_switches(failure | VMAFX_TEST_FAIL_PINNED_EVENT);
    const int err = submit_small_pair(vmaf);
    const bool retained = vmaf_context_has_pinned_events_for_test(vmaf);
    vmafx_test_set_switches(0);
    const int retry = submit_small_pair(vmaf);
    mu_assert_msg(close_cuda_context(vmaf, cu_state));
    mu_assert("event cleanup error propagated", err == -EIO);
    mu_assert("events retained for close", retained);
    mu_assert("damaged pool cannot be reused", retry == -EIO);
    return NULL;
}

static char *test_pinned_event_cleanup_retries_on_close(void)
{
    mu_assert_msg(check_pinned_event_cleanup(VMAFX_TEST_FAIL_AFTER_RING));
    return check_pinned_event_cleanup(VMAFX_TEST_FAIL_PINNED_ALLOC);
}

static char *test_failed_ring_cleanup_allows_only_close(void)
{
    VmafContext *vmaf = NULL;
    VmafCudaState *cu_state = NULL;
    mu_assert_msg(init_cuda_context(&vmaf, &cu_state));
    if (!vmaf)
        return NULL;
    vmafx_test_set_switches(VMAFX_TEST_FAIL_AFTER_RING | VMAFX_TEST_FAIL_RING_ROLLBACK);
    const int err = submit_small_pair(vmaf);
    vmafx_test_set_switches(0);
    const int retry = submit_small_pair(vmaf);
    VmafPicture pic = {0};
    const int fetch = vmaf_cuda_fetch_preallocated_picture(vmaf, &pic);
    if (!fetch)
        (void)vmaf_picture_unref(&pic);
    mu_assert_msg(close_cuda_context(vmaf, cu_state));
    mu_assert("ring cleanup failed", err == -EBUSY);
    mu_assert("retry cannot reuse a damaged ring", retry == -EIO);
    mu_assert("cannot fetch from a damaged ring", fetch == -EIO);
    return NULL;
}

/* A later backend can fail after the first CUDA ring was provisioned. */
static char *test_rollback_releases_only_a_new_ring(void)
{
    VmafContext *vmaf = NULL;
    VmafCudaState *cu_state = NULL;
    mu_assert_msg(init_cuda_threads(&vmaf, &cu_state, 2));
    if (!vmaf)
        return NULL;
    vmafx_test_set_switches(VMAFX_TEST_FAIL_AFTER_RING);
    const int err = submit_small_pair(vmaf);
    vmafx_test_set_switches(0);
    const bool leaked = vmaf_context_has_pinned_events_for_test(vmaf);
    const VmafCudaPictureConfiguration cfg = {
        .pic_params = {.w = 640, .h = 360, .bpc = 8, .pix_fmt = VMAF_PIX_FMT_YUV420P},
        .pic_prealloc_method = VMAF_CUDA_PICTURE_PREALLOCATION_METHOD_HOST,
    };
    const int allocated = vmaf_cuda_preallocate_pictures(vmaf, cfg);
    mu_assert_msg(close_cuda_context(vmaf, cu_state));
    mu_assert("later preparation failed", err == -EIO);
    mu_assert("rollback releases pinned events", !leaked);
    mu_assert("a new geometry can replace the rejected ring", !allocated);
    return NULL;
}

/* Without a conversion target a pair larger than the pool is rejected: the
 * upload copies the pool's extent, so it would be cropped. */
static char *reject_oversized_pair(VmafContext *vmaf)
{
    VmafPicture ref;
    VmafPicture dist;
    int err = vmaf_picture_alloc(&ref, VMAF_PIX_FMT_YUV420P, 10, 640, 360);
    mu_assert("problem during vmaf_picture_alloc(ref)", !err);
    err = vmaf_picture_alloc(&dist, VMAF_PIX_FMT_YUV420P, 10, 640, 360);
    if (err)
        (void)vmaf_picture_unref(&ref);
    mu_assert("problem during vmaf_picture_alloc(dist)", !err);
    err = vmaf_read_pictures(vmaf, &ref, &dist, 0);
    mu_assert("a pair larger than the pool should be rejected", err == -EINVAL);
    return NULL;
}

static char *with_cuda_context(char *(*check)(VmafContext *))
{
    VmafContext *vmaf = NULL;
    VmafCudaState *cu_state = NULL;
    mu_assert_msg(init_cuda_context(&vmaf, &cu_state));
    if (!vmaf)
        return NULL;
    char *const msg = check(vmaf);
    char *const closed = close_cuda_context(vmaf, cu_state);
    mu_assert_msg(msg);
    return closed;
}

static char *check_cuda_pool_rejects_a_larger_pair(VmafContext *vmaf)
{
    VmafCudaPictureConfiguration pic_cfg = {
        .pic_params = {.w = 320, .h = 180, .bpc = 10, .pix_fmt = VMAF_PIX_FMT_YUV420P},
        .pic_prealloc_method = VMAF_CUDA_PICTURE_PREALLOCATION_METHOD_HOST,
    };
    int err = vmaf_cuda_preallocate_pictures(vmaf, pic_cfg);
    mu_assert("problem during vmaf_cuda_preallocate_pictures", !err);

    mu_assert_msg(reject_oversized_pair(vmaf));
    mu_assert("explicit preallocation retained",
              vmaf_cuda_preallocate_pictures(vmaf, pic_cfg) == -EBUSY);

    return NULL;
}

static char *test_cuda_pool_rejects_a_larger_pair(void)
{
    return with_cuda_context(check_cuda_pool_rejects_a_larger_pair);
}

/* A pair smaller than the pool is rejected too: a copy of the pool extent would
 * read past the end of its planes. */
static char *check_cuda_pool_rejects_picture_that_does_not_match(VmafContext *vmaf)
{
    VmafCudaPictureConfiguration pic_cfg = {
        .pic_params =
            {
                .w = 1920,
                .h = 1080,
                .bpc = 8,
                .pix_fmt = VMAF_PIX_FMT_YUV420P,
            },
        .pic_prealloc_method = VMAF_CUDA_PICTURE_PREALLOCATION_METHOD_HOST,
    };
    int err = vmaf_cuda_preallocate_pictures(vmaf, pic_cfg);
    mu_assert("problem during vmaf_cuda_preallocate_pictures", !err);

    VmafPicture ref;
    VmafPicture dist;
    err = vmaf_picture_alloc(&ref, VMAF_PIX_FMT_YUV420P, 8, 1920, 720);
    mu_assert("problem during vmaf_picture_alloc(ref)", !err);
    err = vmaf_picture_alloc(&dist, VMAF_PIX_FMT_YUV420P, 8, 1920, 720);
    if (err)
        mu_assert("release ref", !vmaf_picture_unref(&ref));
    mu_assert("problem during vmaf_picture_alloc(dist)", !err);
    err = vmaf_read_pictures(vmaf, &ref, &dist, 0);
    mu_assert("a picture that does not match the pool must be refused", err == -EINVAL);

    return NULL;
}

static char *test_cuda_pool_rejects_picture_that_does_not_match(void)
{
    return with_cuda_context(check_cuda_pool_rejects_picture_that_does_not_match);
}

static char *run_pool_match_tests(void)
{
    mu_run_test(test_cuda_pool_rejects_picture_that_does_not_match);
#ifdef HAVE_ZIMG
    mu_run_test(test_cuda_pool_may_match_conversion_target);
#endif
    return NULL;
}

static char *run_pool_extent_tests(void)
{
    mu_run_test(test_cuda_pool_rejects_a_larger_pair);
    mu_run_test(test_rollback_releases_only_a_new_ring);
    mu_run_test(test_failed_ring_cleanup_allows_only_close);
    mu_run_test(test_explicit_ring_failure_preserves_auto_allocation);
    mu_run_test(test_ring_fetch_failure_stops_upload);
    mu_run_test(test_pinned_event_cleanup_retries_on_close);
    return run_pool_match_tests();
}

char *run_tests(void)
{
    mu_run_test(test_cuda_skip_requires_missing_runtime_or_device);
    mu_run_test(test_cuda_no_init);
    mu_run_test(test_cuda_picture_preallocation_method_none);
    mu_run_test(test_cuda_picture_preallocation_method_host);
    mu_run_test(test_cuda_picture_preallocation_method_host_pinned);
    mu_run_test(test_cuda_picture_preallocation_method_device);
    mu_run_test(test_cuda_cli_preallocate_pinned_pool);
    return run_pool_extent_tests();
}

/* NOLINTEND(modernize-use-nullptr) */
