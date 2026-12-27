/**
 *
 *  Copyright 2026 Lusoris
 *
 * SPDX-License-Identifier: EUPL-1.2
 */

/*
 * Regression test for Fable finding libvmaf-bpc-validation-and-or.
 *
 * validate_pic_params() used && instead of || for the bpc check:
 *
 *   WRONG:  if ((ref->bpc != dist->bpc) && (ref->bpc != vmaf->pic_params.bpc))
 *   FIXED:  if ((ref->bpc != dist->bpc) || (ref->bpc != vmaf->pic_params.bpc))
 *
 * With the && form, on frame 0 pic_params.bpc is set from ref->bpc immediately
 * before the check, so the second term (ref->bpc != vmaf->pic_params.bpc) is
 * always false — the whole && is false — and a ref=8bpc/dist=10bpc pair is
 * silently accepted.  The fix changes && to || (matching the sibling w, h, and
 * pix_fmt checks) so any bpc mismatch is rejected with -EINVAL.
 *
 * This test pins that contract: submitting mismatched-bpc pictures via
 * vmaf_read_pictures must return -EINVAL on the very first frame.
 */

#include "test.h"

/* NOLINTBEGIN(modernize-use-nullptr): C translation unit. The fork builds C as
 * C23, where clang-tidy also proposes the `nullptr` keyword, but MSVC's
 * documented /std:clatest C23 feature set does not include `nullptr` while the
 * required Windows build compiles this TU with cl.exe, and this file mirrors
 * the C spelling of the surface it exercises. ADR-1138. */

#include "libvmaf/libvmaf.h"
#include "libvmaf/picture.h"
#include "libvmaf_priv.h"

#include <errno.h>
#include <stdint.h>
#include <stdlib.h>

static VmafContext *init_context(void)
{
    VmafConfiguration cfg = {.log_level = VMAF_LOG_LEVEL_NONE};
    VmafContext *vmaf = NULL;
    int err = vmaf_init(&vmaf, cfg);
    return err == 0 ? vmaf : NULL;
}

/*
 * Submit a pair of pictures with the given bpc values.
 * The API consumes both pictures whatever it returns (ADR-1431).
 */
static int submit_frame_bpc(VmafContext *vmaf, unsigned ref_bpc, unsigned dist_bpc, unsigned index)
{
    VmafPicture ref;
    VmafPicture dist;
    int err = vmaf_picture_alloc(&ref, VMAF_PIX_FMT_YUV420P, ref_bpc, 64, 64);
    if (err)
        return err;
    err = vmaf_picture_alloc(&dist, VMAF_PIX_FMT_YUV420P, dist_bpc, 64, 64);
    if (err) {
        (void)vmaf_picture_unref(&ref);
        return err;
    }
    return vmaf_read_pictures(vmaf, &ref, &dist, index);
}

/*
 * Matched bpc (8bpc ref + 8bpc dist) must be accepted on frame 0.
 * Sanity-check that the fix did not break the happy path.
 */
static char *test_matched_bpc_accepted(void)
{
    VmafContext *vmaf = init_context();
    mu_assert("init failed", vmaf != NULL);

    int err = submit_frame_bpc(vmaf, 8, 8, 0);
    mu_assert("matched 8bpc ref+dist must be accepted", err == 0);

    (void)vmaf_close(vmaf);
    return NULL;
}

/*
 * Mismatched bpc (8bpc ref, 10bpc dist) must be rejected on frame 0.
 *
 * Before the fix, validate_pic_params() used &&:
 *   if ((ref->bpc != dist->bpc) && (ref->bpc != vmaf->pic_params.bpc))
 * On frame 0, pic_params.bpc is assigned from ref->bpc immediately before this
 * check, so the second term is always false and the whole && is false — the
 * mismatch was silently accepted.  The || fix catches it.
 */
static char *test_mismatched_bpc_rejected_on_frame_0(void)
{
    VmafContext *vmaf = init_context();
    mu_assert("init failed", vmaf != NULL);

    int err = submit_frame_bpc(vmaf, 8, 10, 0);
    mu_assert("8bpc ref + 10bpc dist must be rejected with -EINVAL on frame 0", err == -EINVAL);

    (void)vmaf_close(vmaf);
    return NULL;
}

/*
 * Mismatched bpc (10bpc ref, 8bpc dist) must also be rejected.
 * Exercises the ref->bpc != dist->bpc arm of the ||.
 */
static char *test_mismatched_bpc_reversed_rejected(void)
{
    VmafContext *vmaf = init_context();
    mu_assert("init failed", vmaf != NULL);

    int err = submit_frame_bpc(vmaf, 10, 8, 0);
    mu_assert("10bpc ref + 8bpc dist must be rejected with -EINVAL", err == -EINVAL);

    (void)vmaf_close(vmaf);
    return NULL;
}

/*
 * Consistent bpc across frames must be accepted.
 * 10bpc frame 0 followed by 10bpc frame 1 — both match each other and the
 * pic_params recorded on frame 0.
 */
static char *test_consistent_10bpc_across_frames(void)
{
    VmafContext *vmaf = init_context();
    mu_assert("init failed", vmaf != NULL);

    int err = submit_frame_bpc(vmaf, 10, 10, 0);
    mu_assert("10bpc matched pair on frame 0 must be accepted", err == 0);
    err = submit_frame_bpc(vmaf, 10, 10, 1);
    mu_assert("10bpc matched pair on frame 1 must be accepted", err == 0);

    (void)vmaf_close(vmaf);
    return NULL;
}

/*
 * Bpc change mid-stream (frame 0 = 8bpc, frame 1 = 10bpc) must be rejected.
 * Exercises the ref->bpc != vmaf->pic_params.bpc arm of the || on frame 1.
 */
static char *test_bpc_change_mid_stream_rejected(void)
{
    VmafContext *vmaf = init_context();
    mu_assert("init failed", vmaf != NULL);

    int err = submit_frame_bpc(vmaf, 8, 8, 0);
    mu_assert("8bpc matched pair on frame 0 must be accepted", err == 0);
    err = submit_frame_bpc(vmaf, 10, 10, 1);
    mu_assert("bpc change from 8 to 10 on frame 1 must be rejected with -EINVAL", err == -EINVAL);

    (void)vmaf_close(vmaf);
    return NULL;
}

/*
 * A rejected first pair must not become the context's baseline: the next
 * consistent pair is accepted, with another depth and the same index.
 */
static char *test_rejected_first_pair_sets_no_baseline(void)
{
    VmafContext *vmaf = init_context();
    mu_assert("init failed", vmaf != NULL);

    int err = submit_frame_bpc(vmaf, 8, 10, 0);
    mu_assert("8bpc ref + 10bpc dist must be rejected", err == -EINVAL);
    err = submit_frame_bpc(vmaf, 10, 10, 0);
    mu_assert("a consistent pair after a rejected one must be accepted", err == 0);

    (void)vmaf_close(vmaf);
    return NULL;
}

enum { HOST_BUF_TYPE = 0, PINNED_BUF_TYPE = 1, DEVICE_BUF_TYPE = 2 };

/* Submit a pair tagged with `buf_type` and optional sample override `sample0`. */
static int submit_typed_pair(VmafContext *vmaf, unsigned ref_w, unsigned dist_w, unsigned bpc,
                             int buf_type, uint16_t sample0, unsigned index)
{
    VmafPicture ref;
    VmafPicture dist;
    int err = vmaf_picture_alloc(&ref, VMAF_PIX_FMT_YUV420P, bpc, ref_w, 64);
    if (err)
        return err;
    err = vmaf_picture_alloc(&dist, VMAF_PIX_FMT_YUV420P, bpc, dist_w, 64);
    if (err) {
        (void)vmaf_picture_unref(&ref);
        return err;
    }
    if (sample0 && bpc > 8u)
        ((uint16_t *)dist.data[0])[0] = sample0;
    err = vmaf_picture_set_buf_type_for_test(&ref, buf_type);
    if (!err)
        err = vmaf_picture_set_buf_type_for_test(&dist, buf_type);
    if (err) {
        (void)vmaf_picture_unref(&ref);
        (void)vmaf_picture_unref(&dist);
        return err;
    }
    return vmaf_read_pictures(vmaf, &ref, &dist, index);
}

/* Verify rejected later inputs with non-host buf_type leave pic_params.buf_type at HOST. */
static char *check_rejected_later_buf_types(VmafContext *vmaf)
{
    mu_assert("pair size mismatch rejected",
              submit_typed_pair(vmaf, 64, 32, 10, PINNED_BUF_TYPE, 0, 1) == -EINVAL &&
                  vmaf_context_pic_buf_type_for_test(vmaf) == HOST_BUF_TYPE);
    mu_assert("stream size change rejected",
              submit_typed_pair(vmaf, 32, 32, 10, PINNED_BUF_TYPE, 0, 1) == -EINVAL &&
                  vmaf_context_pic_buf_type_for_test(vmaf) == HOST_BUF_TYPE);
    mu_assert("stream bpc change rejected",
              submit_typed_pair(vmaf, 64, 64, 8, PINNED_BUF_TYPE, 0, 1) == -EINVAL &&
                  vmaf_context_pic_buf_type_for_test(vmaf) == HOST_BUF_TYPE);
    mu_assert("out-of-range sample rejected",
              submit_typed_pair(vmaf, 64, 64, 10, PINNED_BUF_TYPE, 1500u, 1) == -EINVAL &&
                  vmaf_context_pic_buf_type_for_test(vmaf) == HOST_BUF_TYPE);
    mu_assert("device sample-range check rejected",
              submit_typed_pair(vmaf, 64, 64, 10, DEVICE_BUF_TYPE, 0, 1) == -ENOTSUP &&
                  vmaf_context_pic_buf_type_for_test(vmaf) == HOST_BUF_TYPE);
    return NULL;
}

/* Later invalid input must leave pic_params.buf_type unchanged. */
static char *test_later_invalid_input_keeps_buf_type(void)
{
    VmafContext *vmaf = init_context();
    mu_assert("init failed", vmaf != NULL);
    mu_assert("enable sample range check", vmaf_set_sample_range_check_enabled(vmaf, 1) == 0);
    mu_assert("frame 0 accepted", submit_frame_bpc(vmaf, 10, 10, 0) == 0);
    mu_assert("frame 0 sets host buf_type",
              vmaf_context_pic_buf_type_for_test(vmaf) == HOST_BUF_TYPE);
    char *msg = check_rejected_later_buf_types(vmaf);
    if (!msg && submit_frame_bpc(vmaf, 10, 10, 1) != 0)
        msg = "valid frame 1 after rejected frames failed";
    if (!msg && vmaf_context_pic_buf_type_for_test(vmaf) != HOST_BUF_TYPE)
        msg = "buf_type changed";
    (void)vmaf_close(vmaf);
    return msg;
}

char *run_tests(void)
{
    mu_run_test(test_matched_bpc_accepted);
    mu_run_test(test_mismatched_bpc_rejected_on_frame_0);
    mu_run_test(test_mismatched_bpc_reversed_rejected);
    mu_run_test(test_consistent_10bpc_across_frames);
    mu_run_test(test_bpc_change_mid_stream_rejected);
    mu_run_test(test_rejected_first_pair_sets_no_baseline);
    mu_run_test(test_later_invalid_input_keeps_buf_type);
    return NULL;
}

/* NOLINTEND(modernize-use-nullptr) */
