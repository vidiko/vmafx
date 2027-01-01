/**
 *
 *  Copyright 2026 Lusoris
 *
 * SPDX-License-Identifier: EUPL-1.2
 */

/*
 * A converter that cannot be closed stays owned: the next conversion, colour
 * change or teardown closes it again, and no pair is converted with the
 * converter of a rejected pair. This file defines the three converter functions
 * the conversion state calls, because the real close never fails.
 */

#include <errno.h>
#include <stdbool.h>
#include <string.h>

#include "conversion_context.h"
#include "libvmaf/picture.h"
#include "test.h"

/* NOLINTBEGIN(modernize-use-nullptr): C translation unit. The fork builds C as
 * C23, where clang-tidy also proposes the `nullptr` keyword, but MSVC's
 * documented /std:clatest C23 feature set does not include `nullptr`. ADR-1138. */

typedef struct Converters {
    unsigned built;
    unsigned closed;
    unsigned close_failures; /* how many of the next closes fail */
    int convert_err;
} Converters;

static Converters converters;

/* The header leaves the type opaque; the converters of this file only count. */
struct VmafPictureConvertContext {
    unsigned number;
};
static VmafPictureConvertContext converter_storage[8];

int vmaf_picture_convert_context_init_with_color(VmafPictureConvertContext **ctx,
                                                 const VmafPicture *src, const VmafColor *src_color,
                                                 const VmafPictureConvertTarget *target)
{
    (void)src;
    (void)src_color;
    (void)target;
    if (converters.built >= sizeof(converter_storage) / sizeof(converter_storage[0]))
        return -ENOMEM;
    *ctx = &converter_storage[converters.built++];
    return 0;
}

int vmaf_picture_convert_context_close(VmafPictureConvertContext *ctx)
{
    if (!ctx)
        return -EINVAL;
    if (converters.close_failures) {
        converters.close_failures--;
        return -EIO;
    }
    converters.closed++;
    return 0;
}

int vmaf_picture_convert(VmafPictureConvertContext *ctx, VmafPicture *dst, const VmafPicture *src)
{
    (void)ctx;
    (void)dst;
    (void)src;
    return converters.convert_err;
}

static const VmafColor bt709 = {
    .range = VMAF_COLOR_RANGE_LIMITED,
    .primaries = VMAF_COLOR_PRIMARIES_BT709,
    .trc = VMAF_COLOR_TRC_BT709,
    .matrix = VMAF_COLOR_MATRIX_BT709,
};

/* A state whose model wants 4:4:4, so every 4:2:0 pair is converted. */
static VmafConversionState converting_state(void)
{
    memset(&converters, 0, sizeof(converters));
    return (VmafConversionState){
        .have_target = true,
        .target = {.pix_fmt = VMAF_PIX_FMT_YUV444P, .bpc = 8, .color = bt709},
        .ref_color = bt709,
        .dist_color = bt709,
    };
}

/* One 4:2:0 pair through `state`; the conversion itself ends with `convert_err`. */
static int convert_one(VmafConversionState *state, int convert_err)
{
    VmafPicture ref;
    VmafPicture dist;
    int err = vmaf_picture_alloc(&ref, VMAF_PIX_FMT_YUV420P, 8, 16, 16);
    if (err)
        return err;
    err = vmaf_picture_alloc(&dist, VMAF_PIX_FMT_YUV420P, 8, 16, 16);
    if (!err) {
        converters.convert_err = convert_err;
        err = vmaf_conversion_state_convert(state, &ref, &dist);
        const int unref_err = vmaf_picture_unref(&dist);
        err = err ? err : unref_err;
    }
    const int unref_err = vmaf_picture_unref(&ref);
    return err ? err : unref_err;
}

static char *test_teardown_retries_a_failed_close(void)
{
    VmafConversionState state = converting_state();
    converters.close_failures = 2;
    mu_assert("the pair is rejected", convert_one(&state, -ENOMEM) == -ENOMEM);
    mu_assert("the open converter is kept", converters.built == 1 && state.ref);
    mu_assert("teardown reports the second failure", vmaf_conversion_state_close(&state) == -EIO);
    mu_assert("the converter is still kept", state.ref && !converters.closed);
    mu_assert("the retry closes it", !vmaf_conversion_state_close(&state));
    mu_assert("nothing stays open", !state.ref && !state.dist && converters.closed == 1);
    return NULL;
}

static char *test_next_pair_gets_its_own_converter(void)
{
    VmafConversionState state = converting_state();
    converters.close_failures = 2;
    mu_assert("the pair is rejected", convert_one(&state, -ENOMEM) == -ENOMEM);
    mu_assert("no conversion while the old converter is open", convert_one(&state, 0) == -EIO);
    mu_assert("no converter was built beside it", converters.built == 1);
    mu_assert("the next pair converts", !convert_one(&state, 0));
    mu_assert("with two new converters, the old one closed",
              converters.built == 3 && converters.closed == 1);
    mu_assert("the new converters are in use", !state.ref_rejected && !state.dist_rejected);
    mu_assert("teardown", !vmaf_conversion_state_close(&state) && converters.closed == 3);
    return NULL;
}

static char *test_colour_change_closes_a_rejected_converter(void)
{
    VmafConversionState state = converting_state();
    converters.close_failures = 2;
    mu_assert("the pair is rejected", convert_one(&state, -ENOMEM) == -ENOMEM);
    mu_assert("the colour stays while the converter is open",
              vmaf_conversion_state_set_input_color(&state, NULL, NULL) == -EIO);
    mu_assert("the colour is set once it is closed",
              !vmaf_conversion_state_set_input_color(&state, NULL, NULL));
    mu_assert("nothing stays open", !state.ref && converters.closed == 1);
    return NULL;
}

static char *test_used_converter_blocks_a_colour_change(void)
{
    VmafConversionState state = converting_state();
    mu_assert("the pair converts", !convert_one(&state, 0));
    mu_assert("the colour is fixed by the first pair",
              vmaf_conversion_state_set_input_color(&state, NULL, NULL) == -EBUSY);
    mu_assert("teardown", !vmaf_conversion_state_close(&state) && converters.closed == 2);
    return NULL;
}

char *run_tests(void)
{
    mu_run_test(test_teardown_retries_a_failed_close);
    mu_run_test(test_next_pair_gets_its_own_converter);
    mu_run_test(test_colour_change_closes_a_rejected_converter);
    mu_run_test(test_used_converter_blocks_a_colour_change);
    return NULL;
}

/* NOLINTEND(modernize-use-nullptr) */
