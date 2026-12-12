/* Copyright 2026 luoye-cpu
 * SPDX-License-Identifier: EUPL-1.2
 */
#include <errno.h>
#include <math.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "dict.h"
#include "feature_collector.h"
#include "feature_extractor.h"
#include "feature_name.h"
#include "integer_adm.h"
#include "integer_adm_kernels.h"
#include "nonfinite_score.h"
#include "vulkan/common.h"

/* The embedded SPIR-V of the integer ADM shader, generated from
 * shaders/integer_adm.comp by vulkan/meson.build (spv_embed.py) and
 * linked into the feature library beside this TU. */
extern const uint32_t integer_adm_spv[];
extern const size_t integer_adm_spv_size;

/*
 * Vulkan integer ADM — the first feature of the in-tree Vulkan integer
 * compute path (draft, #3319). Bit-exact against the CPU integer ADM by
 * construction: the shader is the PoC-validated integer_adm.comp with the
 * fp64-free angle predicate (adm_angle_flag_i64) and the ADR-1402 int32
 * threshold tap; the host-side conclude math below is a line-by-line port
 * of the CPU float expressions (integer_adm.c + integer_adm_kernels.h),
 * exactly as the PoC gate proved on 576x324 and 640x480 against the
 * unmodified CPU extractor on RTX 5080 / RTX 4060 Laptop / Intel
 * RaptorLake-S iGPU (the last one impossible for the fp64 form: iGPUs
 * expose shaderFloat64=0).
 *
 * Draft scope (each item is a declared Known follow-up, not a secret):
 *   - synchronous extract(): one dispatch+wait per frame; no async
 *     submit/collect pipelining yet;
 *   - default-option configuration only: the option table mirrors the CPU
 *     twin entry-for-entry, and init() refuses non-default values with
 *     -ENOSYS instead of silently producing different numbers;
 *   - 8-bit 4:2:0 input only;
 *   - input staging is host-visible memory the shader reads directly (no
 *     device-local copy path yet).
 */

/* ------------------------------------------------------------------ */
/* CPU contract constants (core/src/feature/integer_adm.h).            */
/* ------------------------------------------------------------------ */

#define ADM_NUM_SCALES 4
#define ADM_NUM_BANDS 3
#define ADM_DIV_LOOKUP_SIZE 65537

/* ------------------------------------------------------------------ */
/* Push constants — must mirror `Params` in integer_adm.comp.          */
/* ------------------------------------------------------------------ */

typedef struct {
    uint32_t cur_w;
    uint32_t cur_h;
    uint32_t half_w;
    uint32_t half_h;
    uint32_t buf_stride;
    uint32_t in_stride;
    uint32_t v_shift;
    uint32_t v_add;
    uint32_t h_shift;
    uint32_t i_rfactor_h;
    uint32_t i_rfactor_v;
    uint32_t i_rfactor_d;
    uint32_t num_workgroups_x;
    int32_t gain_hi;
    int32_t gain_lo;
    int32_t active_left;
    int32_t active_top;
    int32_t active_right;
    int32_t active_bottom;
    uint32_t csf_shift_sq;
    uint32_t csf_shift_cub;
    uint32_t csf_shift_accum;
    uint32_t cm_shift_inner;
    uint32_t cm_shift_sub_h;
    uint32_t cm_shift_sub_d;
    uint32_t cm_shift_xsq_h;
    uint32_t cm_shift_xsq_d;
    uint32_t cm_shift_xcub_h;
    uint32_t cm_shift_xcub_d;
} AdmPushConsts; /* 29 x 4 = 116 bytes */

typedef struct {
    int32_t gain_hi;
    int32_t gain_lo;
} GainQ31;

/* snapshot integer_adm_vulkan.c:315-320 (gain limit is 100.0 by default) */
static GainQ31 gain_to_q31(double gain_limit)
{
    int64_t q = (int64_t)llround(gain_limit * (double)(1LL << 31));
    GainQ31 g = {(int32_t)(q >> 16), (int32_t)(q & 0xFFFF)};
    return g;
}

/* snapshot integer_adm_vulkan.c:841-871; verified against CPU
 * adm_cm/i4_adm_cm/adm_csf_den_* shift derivations. */
static void compute_csf_cm_shifts(unsigned hw, unsigned hh, int scale, int active_w, int active_h,
                                  AdmPushConsts *pc)
{
    if (scale == 0) {
        pc->csf_shift_sq = 0;
        pc->csf_shift_cub = 0;
        int area = active_w * active_h;
        int sa = (int)ceil(log2((double)area) - 20.0);
        pc->csf_shift_accum = sa > 0 ? (uint32_t)sa : 0u;
    } else {
        pc->csf_shift_sq = (scale == 2) ? 30u : 31u;
        pc->csf_shift_cub = (uint32_t)ceil(log2((double)active_w));
        pc->csf_shift_accum = (uint32_t)ceil(log2((double)active_h));
    }
    pc->cm_shift_inner = (uint32_t)ceil(log2((double)hh));
    if (scale == 0) {
        pc->cm_shift_sub_h = 10u;
        pc->cm_shift_sub_d = 12u;
        pc->cm_shift_xsq_h = 29u;
        pc->cm_shift_xsq_d = 30u;
        pc->cm_shift_xcub_h = (uint32_t)(ceil(log2((double)hw)) - 4.0);
        pc->cm_shift_xcub_d = (uint32_t)(ceil(log2((double)hw)) - 3.0);
    } else {
        pc->cm_shift_sub_h = 15u;
        pc->cm_shift_sub_d = 15u;
        pc->cm_shift_xsq_h = 30u;
        pc->cm_shift_xsq_d = 30u;
        pc->cm_shift_xcub_h = (uint32_t)ceil(log2((double)hw));
        pc->cm_shift_xcub_d = (uint32_t)ceil(log2((double)hw));
    }
}

/* ------------------------------------------------------------------ */
/* CPU-exact conclude functions (PoC host, verified bit-exact).        */
/* ------------------------------------------------------------------ */

static void conclude_csf_den_host(const uint64_t accum[3], int hh, int hw, int scale, float *result)
{
    const double nvd = DEFAULT_ADM_NORM_VIEW_DIST;
    const int rdh = DEFAULT_ADM_REF_DISPLAY_HEIGHT;
    const double nw = DEFAULT_ADM_NOISE_WEIGHT;

    int left = (int)((double)hw * ADM_BORDER_FACTOR - 0.5);
    int top = (int)((double)hh * ADM_BORDER_FACTOR - 0.5);
    int right = hw - left;
    int bottom = hh - top;

    AdmCsfFactors csf_factors = adm_csf_factors(scale, nvd, rdh, DEFAULT_ADM_CSF_MODE,
                                                DEFAULT_ADM_CSF_SCALE, DEFAULT_ADM_CSF_DIAG_SCALE);
    const float rfactor[3] = {csf_factors.factor1, csf_factors.factor1, csf_factors.factor2};

    float powf_add = powf((float)((double)((bottom - top) * (right - left)) * nw), 1.0f / 3.0f);

    float den_scale = 0.0f;
    for (int b = 0; b < 3; b++) {
        double csf;
        if (scale == 0) {
            int area = (bottom - top) * (right - left);
            int32_t shift_accum = (int32_t)ceil(log2((double)area) - 20.0);
            if (shift_accum < 0)
                shift_accum = 0;
            (void)shift_accum; /* per-row shift already applied in the shader */
            double shift_csf = pow(2.0, 18.0 - (double)shift_accum);
            csf = (double)(accum[b] / shift_csf) * pow((double)rfactor[b], 3.0);
        } else {
            static const uint32_t accum_convert[3] = {32, 27, 23};
            uint32_t shift_cub = (uint32_t)ceil(log2((double)(right - left)));
            uint32_t shift_accum = (uint32_t)ceil(log2((double)(bottom - top)));
            double shift_csf =
                pow(2.0, (double)(accum_convert[scale - 1] - shift_accum - shift_cub));
            csf = (double)(accum[b] / shift_csf) * pow((double)rfactor[b], 3.0);
        }
        den_scale += powf((float)csf, 1.0f / 3.0f) + powf_add;
    }
    *result = den_scale;
}

static void conclude_cm_host(const void *accum_v, int hh, int hw, int scale, float *result)
{
    const double nw = DEFAULT_ADM_NOISE_WEIGHT;

    int left = (int)((double)hw * ADM_BORDER_FACTOR - 0.5);
    int top = (int)((double)hh * ADM_BORDER_FACTOR - 0.5);
    int right = hw - left;
    int bottom = hh - top;
    float powf_add = powf((float)((double)((bottom - top) * (right - left)) * nw), 1.0f / 3.0f);

    float num_scale = 0.0f;
    if (scale == 0) {
        const uint64_t *accum = accum_v;
        uint32_t shift_inner = (uint32_t)ceil(log2((double)hh));
        uint32_t xhcub = (uint32_t)(ceil(log2((double)hw)) - 4.0);
        uint32_t xdcub = (uint32_t)(ceil(log2((double)hw)) - 3.0);
        float f_h = (float)((double)accum[0] / pow(2.0, (double)(52u - xhcub - shift_inner)));
        float f_v = (float)((double)accum[1] / pow(2.0, (double)(52u - xhcub - shift_inner)));
        float f_d = (float)((double)accum[2] / pow(2.0, (double)(57u - xdcub - shift_inner)));
        num_scale = ((powf(f_h, 1.0f / 3.0f) + powf_add) + (powf(f_v, 1.0f / 3.0f) + powf_add)) +
                    (powf(f_d, 1.0f / 3.0f) + powf_add);
    } else {
        const int64_t *accum = accum_v;
        static const uint32_t cm_final_shift[3] = {45u, 39u, 36u};
        uint32_t shift_cub = (uint32_t)ceil(log2((double)hw));
        uint32_t shift_inner = (uint32_t)ceil(log2((double)hh));
        float fs = (float)pow(2.0, (double)(cm_final_shift[scale - 1] - shift_cub - shift_inner));
        float f_h = (float)(accum[0] / fs);
        float f_v = (float)(accum[1] / fs);
        float f_d = (float)(accum[2] / fs);
        num_scale = ((powf(f_h, 1.0f / 3.0f) + powf_add) + (powf(f_v, 1.0f / 3.0f) + powf_add)) +
                    (powf(f_d, 1.0f / 3.0f) + powf_add);
    }
    *result = num_scale;
}

/* ------------------------------------------------------------------ */
/* Extractor state + options                                           */
/* ------------------------------------------------------------------ */

typedef struct AdmVulkanState {
    VmafVulkanState *vk;
    bool vk_owned; /* created locally when no context state was injected */

    unsigned w, h, bpc;
    unsigned scale_w[ADM_NUM_SCALES], scale_h[ADM_NUM_SCALES];
    unsigned scale_hw[ADM_NUM_SCALES], scale_hh[ADM_NUM_SCALES];
    unsigned buf_stride, half_w0, half_h0;
    uint32_t i_rfactor[ADM_NUM_SCALES][3];
    GainQ31 gq;

    /* options (mirror of the CPU twin; defaults enforced at init) */
    bool debug;
    double adm_csf_scale;
    double adm_csf_diag_scale;
    double adm_dlm_weight;
    double adm_enhn_gain_limit;
    double adm_norm_view_dist;
    double adm_norm_view_dist_extra;
    int adm_ref_display_height;
    int adm_csf_mode;
    double adm_noise_weight;
    bool adm_skip_aim;
    bool adm_skip_scale0;
    double adm_min_val;
    double adm_p_norm;

    /* Vulkan objects */
    VkDescriptorSetLayout dsl;
    VkDescriptorPool pool;
    VkDescriptorSet sets[ADM_NUM_SCALES];
    VkPipelineLayout pipe_layout;
    VkPipeline pipelines[4][ADM_NUM_SCALES];
    VkCommandPool cmd_pool;
    VkCommandBuffer cmd;
    VkFence fence;

    VmafxVulkanBuffer src_ref, src_dis, dwt_tmp_ref, dwt_tmp_dis;
    VmafxVulkanBuffer ref_band, dis_band, csf_f, div_lookup;
    VmafxVulkanBuffer accum[ADM_NUM_SCALES];
    uint32_t wg_count[ADM_NUM_SCALES];

    VmafDictionary *feature_name_dict;
} AdmVulkanState;

static const VmafOption options[] = {
    {
        .name = "debug",
        .help = "debug mode: enable additional output",
        .offset = offsetof(AdmVulkanState, debug),
        .type = VMAF_OPT_TYPE_BOOL,
        .default_val.b = false,
    },
    {
        .name = "adm_csf_scale",
        .alias = "scf",
        .help = "scale coefficient for the horizontal & vertical direction terms of CSF",
        .offset = offsetof(AdmVulkanState, adm_csf_scale),
        .type = VMAF_OPT_TYPE_DOUBLE,
        .default_val.d = DEFAULT_ADM_CSF_SCALE,
        .min = 0.0,
        .max = 50.0,
        .flags = VMAF_OPT_FLAG_FEATURE_PARAM | VMAF_OPT_FLAG_DEFAULT_ONLY,
    },
    {
        .name = "adm_csf_diag_scale",
        .alias = "scfd",
        .help = "scale coefficient for the diagonal direction term of CSF",
        .offset = offsetof(AdmVulkanState, adm_csf_diag_scale),
        .type = VMAF_OPT_TYPE_DOUBLE,
        .default_val.d = DEFAULT_ADM_CSF_DIAG_SCALE,
        .min = 0.0,
        .max = 50.0,
        .flags = VMAF_OPT_FLAG_FEATURE_PARAM | VMAF_OPT_FLAG_DEFAULT_ONLY,
    },
    {
        .name = "adm_dlm_weight",
        .alias = "dlmw",
        .help = "linear weighting between DLM and AIM; 1 corresponds to DLM-only",
        .offset = offsetof(AdmVulkanState, adm_dlm_weight),
        .type = VMAF_OPT_TYPE_DOUBLE,
        .default_val.d = 0.5,
        .min = 0.0,
        .max = 1.0,
        .flags = VMAF_OPT_FLAG_FEATURE_PARAM | VMAF_OPT_FLAG_DEFAULT_ONLY,
    },
    {
        .name = "adm_enhn_gain_limit",
        .alias = "egl",
        .help = "enhancement gain imposed on adm, must be >= 1.0, "
                "where 1.0 means the gain is completely disabled",
        .offset = offsetof(AdmVulkanState, adm_enhn_gain_limit),
        .type = VMAF_OPT_TYPE_DOUBLE,
        .default_val.d = DEFAULT_ADM_ENHN_GAIN_LIMIT,
        .min = 1.0,
        .max = DEFAULT_ADM_ENHN_GAIN_LIMIT,
        .flags = VMAF_OPT_FLAG_FEATURE_PARAM | VMAF_OPT_FLAG_DEFAULT_ONLY,
    },
    {
        .name = "adm_norm_view_dist",
        .alias = "nvd",
        .help = "normalized viewing distance = viewing distance / ref display's physical height",
        .offset = offsetof(AdmVulkanState, adm_norm_view_dist),
        .type = VMAF_OPT_TYPE_DOUBLE,
        .default_val.d = DEFAULT_ADM_NORM_VIEW_DIST,
        .min = 0.75,
        .max = 24.0,
        .flags = VMAF_OPT_FLAG_FEATURE_PARAM | VMAF_OPT_FLAG_DEFAULT_ONLY,
    },
    {
        .name = "adm_norm_view_dist_extra",
        .alias = "nvde",
        .help = "second normalized viewing distance; when > 0, ADM is also evaluated at it "
                "from the same DWT and decouple, and its scores carry that distance's nvd "
                "suffix",
        .offset = offsetof(AdmVulkanState, adm_norm_view_dist_extra),
        .type = VMAF_OPT_TYPE_DOUBLE,
        .default_val.d = 0.0,
        .min = 0.0,
        .max = 24.0,
        .flags = VMAF_OPT_FLAG_DEFAULT_ONLY,
    },
    {
        .name = "adm_ref_display_height",
        .alias = "rdh",
        .help = "reference display height in pixels",
        .offset = offsetof(AdmVulkanState, adm_ref_display_height),
        .type = VMAF_OPT_TYPE_INT,
        .default_val.i = DEFAULT_ADM_REF_DISPLAY_HEIGHT,
        .min = 1,
        .max = 4320,
        .flags = VMAF_OPT_FLAG_FEATURE_PARAM | VMAF_OPT_FLAG_DEFAULT_ONLY,
    },
    {
        .name = "adm_csf_mode",
        .alias = "csf",
        .help = "contrast sensitivity function",
        .offset = offsetof(AdmVulkanState, adm_csf_mode),
        .type = VMAF_OPT_TYPE_INT,
        .default_val.i = DEFAULT_ADM_CSF_MODE,
        .min = 0,
        .max = 3,
        .flags = VMAF_OPT_FLAG_FEATURE_PARAM | VMAF_OPT_FLAG_DEFAULT_ONLY,
    },
    {
        .name = "adm_noise_weight",
        .alias = "nw",
        .help = "noise weight",
        .offset = offsetof(AdmVulkanState, adm_noise_weight),
        .type = VMAF_OPT_TYPE_DOUBLE,
        .default_val.d = DEFAULT_ADM_NOISE_WEIGHT,
        .min = 0.0,
        .max = 1500.0,
        .flags = VMAF_OPT_FLAG_FEATURE_PARAM | VMAF_OPT_FLAG_DEFAULT_ONLY,
    },
    {
        .name = "adm_skip_aim",
        .help = "skip the calculation of AIM",
        .offset = offsetof(AdmVulkanState, adm_skip_aim),
        .type = VMAF_OPT_TYPE_BOOL,
        .default_val.b = false,
        .flags = VMAF_OPT_FLAG_DEFAULT_ONLY,
    },
    {
        .name = "adm_skip_scale0",
        .alias = "ssz",
        .help = "skip the calculation of scale 0",
        .offset = offsetof(AdmVulkanState, adm_skip_scale0),
        .type = VMAF_OPT_TYPE_BOOL,
        .default_val.b = false,
        .flags = VMAF_OPT_FLAG_FEATURE_PARAM | VMAF_OPT_FLAG_DEFAULT_ONLY,
    },
    {
        .name = "adm_min_val",
        .alias = "min",
        .help = "minimum value allowed; lower values will be clipped to this value",
        .offset = offsetof(AdmVulkanState, adm_min_val),
        .type = VMAF_OPT_TYPE_DOUBLE,
        .default_val.d = DEFAULT_ADM_MIN_VAL,
        .min = 0.0,
        .max = 1.0,
        .flags = VMAF_OPT_FLAG_FEATURE_PARAM | VMAF_OPT_FLAG_DEFAULT_ONLY,
    },
    {
        .name = "adm_p_norm",
        .alias = "apn",
        .help = "p-norm exponent for fixed-point ADM contrast-measure finalisation",
        .offset = offsetof(AdmVulkanState, adm_p_norm),
        .type = VMAF_OPT_TYPE_DOUBLE,
        .default_val.d = 3.0,
        .min = 1.0,
        .max = 20.0,
        .flags = VMAF_OPT_FLAG_FEATURE_PARAM | VMAF_OPT_FLAG_DEFAULT_ONLY,
    },
    {0}};

/* The draft honours the configuration the bit-exactness gate validated:
 * every FEATURE_PARAM option must be at its default (the conclude math and
 * the push constants embed exactly those values). `debug` is accepted as a
 * no-op. Anything else is refused with -ENOSYS instead of silently
 * producing different numbers. */
static int check_default_configuration(const AdmVulkanState *s)
{
    if (s->adm_csf_scale != DEFAULT_ADM_CSF_SCALE ||
        s->adm_csf_diag_scale != DEFAULT_ADM_CSF_DIAG_SCALE || s->adm_dlm_weight != 0.5 ||
        s->adm_enhn_gain_limit != DEFAULT_ADM_ENHN_GAIN_LIMIT ||
        s->adm_norm_view_dist != DEFAULT_ADM_NORM_VIEW_DIST || s->adm_norm_view_dist_extra != 0.0 ||
        s->adm_ref_display_height != DEFAULT_ADM_REF_DISPLAY_HEIGHT ||
        s->adm_csf_mode != DEFAULT_ADM_CSF_MODE ||
        s->adm_noise_weight != DEFAULT_ADM_NOISE_WEIGHT || s->adm_skip_aim || s->adm_skip_scale0 ||
        s->adm_min_val != DEFAULT_ADM_MIN_VAL || s->adm_p_norm != 3.0) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR,
                 "integer_adm_vulkan: draft honours the default configuration "
                 "only (non-default ADM option; see #3319 Known follow-ups)\n");
        return -ENOSYS;
    }
    return 0;
}

/* ------------------------------------------------------------------ */
/* init / close                                                        */
/* ------------------------------------------------------------------ */

static int create_pipelines(AdmVulkanState *s)
{
    VkShaderModuleCreateInfo smci;
    memset(&smci, 0, sizeof(smci));
    smci.sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO;
    smci.codeSize = integer_adm_spv_size;
    smci.pCode = integer_adm_spv;
    VkShaderModule module;
    VkResult r = s->vk->fn.CreateShaderModule(s->vk->device, &smci, NULL, &module);
    if (r != VK_SUCCESS)
        return -ENOMEM;

    for (int st = 0; st < 4; st++) {
        for (int sc = 0; sc < ADM_NUM_SCALES; sc++) {
            struct {
                int32_t width, height, bpc, scale, stage;
            } spec = {(int32_t)s->w, (int32_t)s->h, 8, sc, st};
            VkSpecializationMapEntry map[5];
            for (int e = 0; e < 5; e++) {
                map[e].constantID = (uint32_t)e;
                map[e].offset = (uint32_t)(e * 4);
                map[e].size = 4;
            }
            VkSpecializationInfo si;
            memset(&si, 0, sizeof(si));
            si.mapEntryCount = 5;
            si.pMapEntries = map;
            si.dataSize = sizeof(spec);
            si.pData = &spec;
            VkPipelineShaderStageCreateInfo stage;
            memset(&stage, 0, sizeof(stage));
            stage.sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO;
            stage.stage = VK_SHADER_STAGE_COMPUTE_BIT;
            stage.module = module;
            stage.pName = "main";
            stage.pSpecializationInfo = &si;
            VkComputePipelineCreateInfo cpci;
            memset(&cpci, 0, sizeof(cpci));
            cpci.sType = VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO;
            cpci.stage = stage;
            cpci.layout = s->pipe_layout;
            r = s->vk->fn.CreateComputePipelines(s->vk->device, NULL, 1, &cpci, NULL,
                                                 &s->pipelines[st][sc]);
            if (r != VK_SUCCESS) {
                for (int st2 = 0; st2 < 4; st2++)
                    for (int sc2 = 0; sc2 < ADM_NUM_SCALES; sc2++)
                        if (s->pipelines[st2][sc2]) {
                            s->vk->fn.DestroyPipeline(s->vk->device, s->pipelines[st2][sc2], NULL);
                            s->pipelines[st2][sc2] = NULL;
                        }
                s->vk->fn.DestroyShaderModule(s->vk->device, module, NULL);
                return -ENOMEM;
            }
        }
    }
    s->vk->fn.DestroyShaderModule(s->vk->device, module, NULL);
    return 0;
}

static void set_scale_geometry(AdmVulkanState *s, unsigned w, unsigned h)
{
    unsigned cw = w, ch = h;
    for (int sc = 0; sc < ADM_NUM_SCALES; sc++) {
        s->scale_w[sc] = cw;
        s->scale_h[sc] = ch;
        s->scale_hw[sc] = (cw + 1) / 2;
        s->scale_hh[sc] = (ch + 1) / 2;
        cw = s->scale_hw[sc];
        ch = s->scale_hh[sc];
    }
    s->half_w0 = s->scale_hw[0];
    s->half_h0 = s->scale_hh[0];
    s->buf_stride = (s->half_w0 + 3u) & ~3u;
}

static void set_integer_rfactors(AdmVulkanState *s)
{
    const double nvd = DEFAULT_ADM_NORM_VIEW_DIST;
    const int rdh = DEFAULT_ADM_REF_DISPLAY_HEIGHT;
    const double csf_scale = DEFAULT_ADM_CSF_SCALE;
    const double diag_scale = DEFAULT_ADM_CSF_DIAG_SCALE;
    const int hardcode =
        (fabs(nvd * rdh - DEFAULT_ADM_NORM_VIEW_DIST * DEFAULT_ADM_REF_DISPLAY_HEIGHT) < 1.0e-8);
    for (int sc = 0; sc < ADM_NUM_SCALES; sc++) {
        const AdmCsfFactors factors =
            adm_csf_factors(sc, nvd, rdh, DEFAULT_ADM_CSF_MODE, csf_scale, diag_scale);
        const float f1 = factors.factor1;
        const float f2 = factors.factor2;
        if (sc == 0 && hardcode) {
            /* CPU tabulates {36453,36453,49417} for default geometry +
             * WATSON97 (adm_csf_fixed_point.h:221-223). */
            s->i_rfactor[0][0] = 36453;
            s->i_rfactor[0][1] = 36453;
            s->i_rfactor[0][2] = 49417;
        } else if (sc == 0) {
            s->i_rfactor[0][0] = (uint32_t)((double)f1 * pow(2.0, 21.0));
            s->i_rfactor[0][1] = (uint32_t)((double)f1 * pow(2.0, 21.0));
            s->i_rfactor[0][2] = (uint32_t)((double)f2 * pow(2.0, 23.0));
        } else {
            s->i_rfactor[sc][0] = (uint32_t)((double)f1 * pow(2.0, 32.0));
            s->i_rfactor[sc][1] = (uint32_t)((double)f1 * pow(2.0, 32.0));
            s->i_rfactor[sc][2] = (uint32_t)((double)f2 * pow(2.0, 32.0));
        }
    }
}

static int check_storage_buffer_range(const AdmVulkanState *s, const char *name, VkDeviceSize size)
{
    const VkDeviceSize limit = s->vk->props.limits.maxStorageBufferRange;
    if (size <= limit)
        return 0;
    vmaf_log(VMAF_LOG_LEVEL_ERROR,
             "integer_adm_vulkan: %s needs %llu bytes, above maxStorageBufferRange %llu\n", name,
             (unsigned long long)size, (unsigned long long)limit);
    return -ENODEV;
}

static int check_work_buffer_sizes(const AdmVulkanState *s)
{
    const VkDeviceSize src_row_bytes = (VkDeviceSize)(((s->w + 3u) >> 2) * 4u);
    const VkDeviceSize src_size = src_row_bytes * s->h;
    const VkDeviceSize dwt_size = (VkDeviceSize)s->w * 2 * s->half_h0 * 4;
    const VkDeviceSize band_size = (VkDeviceSize)4 * s->buf_stride * s->half_h0 * 4;
    const VkDeviceSize csf_size = (VkDeviceSize)3 * s->buf_stride * s->half_h0 * 4;
    int err = check_storage_buffer_range(s, "src_ref", src_size);
    if (!err)
        err = check_storage_buffer_range(s, "src_dis", src_size);
    if (!err)
        err = check_storage_buffer_range(s, "dwt_tmp_ref", dwt_size);
    if (!err)
        err = check_storage_buffer_range(s, "dwt_tmp_dis", dwt_size);
    if (!err)
        err = check_storage_buffer_range(s, "ref_band", band_size);
    if (!err)
        err = check_storage_buffer_range(s, "dis_band", band_size);
    if (!err)
        err = check_storage_buffer_range(s, "csf_f", csf_size);
    if (!err)
        err = check_storage_buffer_range(s, "div_lookup", (VkDeviceSize)ADM_DIV_LOOKUP_SIZE * 4);
    return err;
}

static int set_accum_geometry(AdmVulkanState *s)
{
    for (int sc = 0; sc < ADM_NUM_SCALES; sc++) {
        int top = (int)((double)s->scale_hh[sc] * ADM_BORDER_FACTOR - 0.5);
        if (top < 0)
            top = 0;
        int bottom = (int)s->scale_hh[sc] - top;
        unsigned num_rows = (unsigned)(bottom - top);
        if (num_rows == 0)
            num_rows = 1;
        s->wg_count[sc] = 3u * num_rows;
        if (s->wg_count[sc] > s->vk->props.limits.maxComputeWorkGroupCount[0]) {
            vmaf_log(VMAF_LOG_LEVEL_ERROR,
                     "integer_adm_vulkan: stage-3 dispatch needs %u workgroups, above "
                     "maxComputeWorkGroupCount[0] %u\n",
                     s->wg_count[sc], s->vk->props.limits.maxComputeWorkGroupCount[0]);
            return -ENODEV;
        }
        const int err =
            check_storage_buffer_range(s, "accum", (VkDeviceSize)s->wg_count[sc] * 6 * 8);
        if (err)
            return err;
    }
    return 0;
}

static int create_accum_buffers(AdmVulkanState *s)
{
    for (int sc = 0; sc < ADM_NUM_SCALES; sc++) {
        const int err = vmafx_vulkan_create_buffer(s->vk, (VkDeviceSize)s->wg_count[sc] * 6 * 8,
                                                   true, &s->accum[sc]);
        if (err)
            return err;
    }
    return 0;
}

static int create_work_buffers(AdmVulkanState *s)
{
    const unsigned w = s->w, h = s->h;
    const VkDeviceSize src_row_bytes = (VkDeviceSize)(((w + 3u) >> 2) * 4u);
    int err = check_work_buffer_sizes(s);
    if (!err)
        err = set_accum_geometry(s);
    if (err)
        return err;
    err = vmafx_vulkan_create_buffer(s->vk, src_row_bytes * h, true, &s->src_ref);
    if (!err)
        err = vmafx_vulkan_create_buffer(s->vk, src_row_bytes * h, true, &s->src_dis);
    if (!err)
        err = vmafx_vulkan_create_buffer(s->vk, (VkDeviceSize)w * 2 * s->half_h0 * 4, true,
                                         &s->dwt_tmp_ref);
    if (!err)
        err = vmafx_vulkan_create_buffer(s->vk, (VkDeviceSize)w * 2 * s->half_h0 * 4, true,
                                         &s->dwt_tmp_dis);
    if (!err)
        err = vmafx_vulkan_create_buffer(s->vk, (VkDeviceSize)4 * s->buf_stride * s->half_h0 * 4,
                                         true, &s->ref_band);
    if (!err)
        err = vmafx_vulkan_create_buffer(s->vk, (VkDeviceSize)4 * s->buf_stride * s->half_h0 * 4,
                                         true, &s->dis_band);
    if (!err)
        err = vmafx_vulkan_create_buffer(s->vk, (VkDeviceSize)3 * s->buf_stride * s->half_h0 * 4,
                                         true, &s->csf_f);
    if (!err)
        err = vmafx_vulkan_create_buffer(s->vk, (VkDeviceSize)ADM_DIV_LOOKUP_SIZE * 4, true,
                                         &s->div_lookup);
    if (!err)
        err = create_accum_buffers(s);
    return err;
}

static void fill_div_lookup(AdmVulkanState *s)
{
    int32_t *lut = (int32_t *)s->div_lookup.mapped;
    const int32_t Q = 1073741824;
    for (int i = 1; i <= 32768; i++) {
        int32_t recip = (int32_t)(Q / i);
        lut[32768 + i] = recip;
        lut[32768 - i] = 0 - recip;
    }
}

static int create_descriptor_layout(AdmVulkanState *s)
{
    VkDescriptorSetLayoutBinding bindings[9];
    for (int b = 0; b < 9; b++) {
        memset(&bindings[b], 0, sizeof(bindings[b]));
        bindings[b].binding = (uint32_t)b;
        bindings[b].descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;
        bindings[b].descriptorCount = 1;
        bindings[b].stageFlags = VK_SHADER_STAGE_COMPUTE_BIT;
    }
    VkDescriptorSetLayoutCreateInfo dlci;
    memset(&dlci, 0, sizeof(dlci));
    dlci.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO;
    dlci.bindingCount = 9;
    dlci.pBindings = bindings;
    VkDescriptorSetLayout dsl = VK_NULL_HANDLE;
    if (s->vk->fn.CreateDescriptorSetLayout(s->vk->device, &dlci, NULL, &dsl) != VK_SUCCESS)
        return -ENOMEM;
    s->dsl = dsl;

    VkDescriptorPoolSize ps;
    memset(&ps, 0, sizeof(ps));
    ps.type = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;
    ps.descriptorCount = 9 * ADM_NUM_SCALES;
    VkDescriptorPoolCreateInfo pci;
    memset(&pci, 0, sizeof(pci));
    pci.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO;
    pci.maxSets = ADM_NUM_SCALES;
    pci.poolSizeCount = 1;
    pci.pPoolSizes = &ps;
    VkDescriptorPool pool = VK_NULL_HANDLE;
    if (s->vk->fn.CreateDescriptorPool(s->vk->device, &pci, NULL, &pool) != VK_SUCCESS)
        return -ENOMEM;
    s->pool = pool;
    return 0;
}

static int allocate_descriptor_sets(AdmVulkanState *s)
{
    VkDescriptorSetLayout layouts[ADM_NUM_SCALES];
    for (int sc = 0; sc < ADM_NUM_SCALES; sc++)
        layouts[sc] = s->dsl;
    VkDescriptorSetAllocateInfo sai;
    memset(&sai, 0, sizeof(sai));
    sai.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO;
    sai.descriptorPool = s->pool;
    sai.descriptorSetCount = ADM_NUM_SCALES;
    sai.pSetLayouts = layouts;
    if (s->vk->fn.AllocateDescriptorSets(s->vk->device, &sai, s->sets) != VK_SUCCESS)
        return -ENOMEM;
    return 0;
}

static void write_descriptor_sets(AdmVulkanState *s)
{
    for (int sc = 0; sc < ADM_NUM_SCALES; sc++) {
        VkDescriptorBufferInfo dbi[9] = {
            {s->src_ref.buf, 0, VK_WHOLE_SIZE},     /* 0 ref_src */
            {s->dwt_tmp_ref.buf, 0, VK_WHOLE_SIZE}, /* 1 dwt_tmp_ref */
            {s->dwt_tmp_dis.buf, 0, VK_WHOLE_SIZE}, /* 2 dwt_tmp_dis */
            {s->ref_band.buf, 0, VK_WHOLE_SIZE},    /* 3 ref_band */
            {s->dis_band.buf, 0, VK_WHOLE_SIZE},    /* 4 dis_band */
            {s->csf_f.buf, 0, VK_WHOLE_SIZE},       /* 5 csf_f */
            {s->div_lookup.buf, 0, VK_WHOLE_SIZE},  /* 6 div_lookup */
            {s->accum[sc].buf, 0, VK_WHOLE_SIZE},   /* 7 accum_out */
            {s->src_dis.buf, 0, VK_WHOLE_SIZE},     /* 8 dis_src */
        };
        VkWriteDescriptorSet writes[9];
        for (int b = 0; b < 9; b++) {
            memset(&writes[b], 0, sizeof(writes[b]));
            writes[b].sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET;
            writes[b].dstSet = s->sets[sc];
            writes[b].dstBinding = (uint32_t)b;
            writes[b].descriptorCount = 1;
            writes[b].descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;
            writes[b].pBufferInfo = &dbi[b];
        }
        s->vk->fn.UpdateDescriptorSets(s->vk->device, 9, writes, 0, NULL);
    }
}

static int create_descriptors(AdmVulkanState *s)
{
    int err = create_descriptor_layout(s);
    if (err)
        return err;
    err = allocate_descriptor_sets(s);
    if (err)
        return err;
    write_descriptor_sets(s);
    return 0;
}

static int create_pipeline_layout(AdmVulkanState *s)
{
    VkPushConstantRange pcr = {VK_SHADER_STAGE_COMPUTE_BIT, 0, (uint32_t)sizeof(AdmPushConsts)};
    VkPipelineLayoutCreateInfo plci;
    memset(&plci, 0, sizeof(plci));
    plci.sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO;
    plci.setLayoutCount = 1;
    plci.pSetLayouts = &s->dsl;
    plci.pushConstantRangeCount = 1;
    plci.pPushConstantRanges = &pcr;
    if (s->vk->fn.CreatePipelineLayout(s->vk->device, &plci, NULL, &s->pipe_layout) != VK_SUCCESS)
        return -ENOMEM;
    return 0;
}

static int create_command_resources(AdmVulkanState *s)
{
    VkCommandPoolCreateInfo cpoi;
    memset(&cpoi, 0, sizeof(cpoi));
    cpoi.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO;
    cpoi.flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
    cpoi.queueFamilyIndex = s->vk->compute_queue_family;
    if (s->vk->fn.CreateCommandPool(s->vk->device, &cpoi, NULL, &s->cmd_pool) != VK_SUCCESS)
        return -ENOMEM;
    VkCommandBufferAllocateInfo cbai;
    memset(&cbai, 0, sizeof(cbai));
    cbai.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO;
    cbai.commandPool = s->cmd_pool;
    cbai.level = VK_COMMAND_BUFFER_LEVEL_PRIMARY;
    cbai.commandBufferCount = 1;
    if (s->vk->fn.AllocateCommandBuffers(s->vk->device, &cbai, &s->cmd) != VK_SUCCESS)
        return -ENOMEM;
    VkFenceCreateInfo fci;
    memset(&fci, 0, sizeof(fci));
    fci.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO;
    if (s->vk->fn.CreateFence(s->vk->device, &fci, NULL, &s->fence) != VK_SUCCESS)
        return -ENOMEM;
    return 0;
}

static int release_extractor_resources(AdmVulkanState *s, int err)
{
    if (s->vk) {
        (void)vmaf_dictionary_free(&s->feature_name_dict);
        if (s->fence)
            s->vk->fn.DestroyFence(s->vk->device, s->fence, NULL);
        if (s->cmd_pool)
            s->vk->fn.DestroyCommandPool(s->vk->device, s->cmd_pool, NULL);
        for (int st = 0; st < 4; st++)
            for (int sc = 0; sc < ADM_NUM_SCALES; sc++)
                if (s->pipelines[st][sc])
                    s->vk->fn.DestroyPipeline(s->vk->device, s->pipelines[st][sc], NULL);
        if (s->pipe_layout)
            s->vk->fn.DestroyPipelineLayout(s->vk->device, s->pipe_layout, NULL);
        if (s->pool)
            s->vk->fn.DestroyDescriptorPool(s->vk->device, s->pool, NULL);
        if (s->dsl)
            s->vk->fn.DestroyDescriptorSetLayout(s->vk->device, s->dsl, NULL);
        for (int sc = 0; sc < ADM_NUM_SCALES; sc++)
            vmafx_vulkan_destroy_buffer(s->vk, &s->accum[sc]);
        vmafx_vulkan_destroy_buffer(s->vk, &s->div_lookup);
        vmafx_vulkan_destroy_buffer(s->vk, &s->csf_f);
        vmafx_vulkan_destroy_buffer(s->vk, &s->dis_band);
        vmafx_vulkan_destroy_buffer(s->vk, &s->ref_band);
        vmafx_vulkan_destroy_buffer(s->vk, &s->dwt_tmp_dis);
        vmafx_vulkan_destroy_buffer(s->vk, &s->dwt_tmp_ref);
        vmafx_vulkan_destroy_buffer(s->vk, &s->src_dis);
        vmafx_vulkan_destroy_buffer(s->vk, &s->src_ref);
    }
    if (s->vk_owned) {
        vmafx_vulkan_state_destroy(s->vk);
        s->vk = NULL;
    }
    return err;
}

static int create_gpu_resources(AdmVulkanState *s)
{
    int err = create_work_buffers(s);
    if (err)
        return err;
    fill_div_lookup(s);
    err = create_descriptors(s);
    if (err)
        return err;
    err = create_pipeline_layout(s);
    if (err)
        return err;
    err = create_pipelines(s);
    if (err)
        return err;
    return create_command_resources(s);
}

static int init(VmafFeatureExtractor *fex, enum VmafPixelFormat pix_fmt, unsigned bpc, unsigned w,
                unsigned h)
{
    AdmVulkanState *s = fex->priv;
    s->w = w;
    s->h = h;
    s->bpc = bpc;

    if (bpc != 8 || pix_fmt != VMAF_PIX_FMT_YUV420P) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR,
                 "integer_adm_vulkan: draft supports 8-bit 4:2:0 only "
                 "(got bpc=%u fmt=%d; see #3319 Known follow-ups)\n",
                 bpc, (int)pix_fmt);
        return -ENOSYS;
    }

    int err = adm_frame_size_check("integer_adm_vulkan", w, h);
    if (err)
        return err;

    err = check_default_configuration(s);
    if (err)
        return err;

    /* Device: framework-injected state, else a local one (self-contained
     * path, used by the parity test without a context). */
    if (fex->vulkan_state) {
        s->vk = fex->vulkan_state;
        s->vk_owned = false;
    } else {
        err = vmafx_vulkan_state_create(&s->vk, -1);
        if (err)
            return err;
        s->vk_owned = true;
    }

    set_scale_geometry(s, w, h);
    set_integer_rfactors(s);
    s->gq = gain_to_q31(DEFAULT_ADM_ENHN_GAIN_LIMIT);

    err = create_gpu_resources(s);
    if (err)
        return release_extractor_resources(s, err);

    s->feature_name_dict =
        vmaf_feature_name_dict_from_provided_features(fex->provided_features, options, s);
    if (!s->feature_name_dict)
        return release_extractor_resources(s, -ENOMEM);
    return 0;
}

static int close_fex(VmafFeatureExtractor *fex)
{
    AdmVulkanState *s = fex->priv;
    if (!s)
        return 0;
    if (s->vk && s->vk->device) {
        const int lock_err = pthread_mutex_lock(&s->vk->queue_lock);
        VkResult r = VK_SUCCESS;
        if (lock_err) {
            vmaf_log(VMAF_LOG_LEVEL_ERROR, "integer_adm_vulkan: queue lock: %s\n",
                     strerror(lock_err));
        } else {
            r = s->vk->fn.DeviceWaitIdle(s->vk->device);
            const int unlock_err = pthread_mutex_unlock(&s->vk->queue_lock);
            if (unlock_err)
                vmaf_log(VMAF_LOG_LEVEL_ERROR, "integer_adm_vulkan: queue unlock: %s\n",
                         strerror(unlock_err));
        }
        if (!lock_err && r != VK_SUCCESS)
            vmaf_log(VMAF_LOG_LEVEL_ERROR, "integer_adm_vulkan: vkDeviceWaitIdle: %s\n",
                     vmafx_vulkan_result_str(r));
    }
    release_extractor_resources(s, 0);
    return 0;
}

/* ------------------------------------------------------------------ */
/* extract: upload -> record 16 dispatches -> wait -> reduce -> emit   */
/* ------------------------------------------------------------------ */

static void fill_push_constants(AdmVulkanState *s, int sc, AdmPushConsts *pc)
{
    const unsigned cw = s->scale_w[sc], ch = s->scale_h[sc];
    const unsigned hw = s->scale_hw[sc], hh = s->scale_hh[sc];
    uint32_t v_shift, v_add, h_shift;
    if (sc == 0) {
        v_shift = 8;
        v_add = 128;
        h_shift = 16;
    } else if (sc == 1) {
        v_shift = 0;
        v_add = 0;
        h_shift = 15;
    } else if (sc == 2) {
        v_shift = 16;
        v_add = 32768;
        h_shift = 16;
    } else {
        v_shift = 16;
        v_add = 32768;
        h_shift = 15;
    }
    int left = (int)((double)hw * ADM_BORDER_FACTOR - 0.5);
    int top = (int)((double)hh * ADM_BORDER_FACTOR - 0.5);
    if (left < 0)
        left = 0;
    if (top < 0)
        top = 0;
    int right = (int)hw - left;
    int bottom = (int)hh - top;
    int active_w = right - left, active_h = bottom - top;
    unsigned in_stride = (sc == 0) ? s->w : s->buf_stride;

    memset(pc, 0, sizeof(*pc));
    pc->cur_w = cw;
    pc->cur_h = ch;
    pc->half_w = hw;
    pc->half_h = hh;
    pc->buf_stride = s->buf_stride;
    pc->in_stride = in_stride;
    pc->v_shift = v_shift;
    pc->v_add = v_add;
    pc->h_shift = h_shift;
    pc->i_rfactor_h = s->i_rfactor[sc][0];
    pc->i_rfactor_v = s->i_rfactor[sc][1];
    pc->i_rfactor_d = s->i_rfactor[sc][2];
    pc->num_workgroups_x = 1;
    pc->gain_hi = s->gq.gain_hi;
    pc->gain_lo = s->gq.gain_lo;
    pc->active_left = left;
    pc->active_top = top;
    pc->active_right = right;
    pc->active_bottom = bottom;
    compute_csf_cm_shifts(hw, hh, sc, active_w, active_h, pc);
}

static void dispatch_scale(AdmVulkanState *s, int sc)
{
    AdmPushConsts pc;
    fill_push_constants(s, sc, &pc);
    VkMemoryBarrier mb;
    memset(&mb, 0, sizeof(mb));
    mb.sType = VK_STRUCTURE_TYPE_MEMORY_BARRIER;
    mb.srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT;
    mb.dstAccessMask = VK_ACCESS_SHADER_READ_BIT | VK_ACCESS_SHADER_WRITE_BIT;

    s->vk->fn.CmdBindPipeline(s->cmd, VK_PIPELINE_BIND_POINT_COMPUTE, s->pipelines[0][sc]);
    s->vk->fn.CmdBindDescriptorSets(s->cmd, VK_PIPELINE_BIND_POINT_COMPUTE, s->pipe_layout, 0, 1,
                                    &s->sets[sc], 0, NULL);
    s->vk->fn.CmdPushConstants(s->cmd, s->pipe_layout, VK_SHADER_STAGE_COMPUTE_BIT, 0, sizeof(pc),
                               &pc);
    s->vk->fn.CmdDispatch(s->cmd, (s->scale_w[sc] + 15u) / 16u, (s->scale_hh[sc] + 15u) / 16u, 2);
    s->vk->fn.CmdPipelineBarrier(s->cmd, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
                                 VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, 0, 1, &mb, 0, NULL, 0, NULL);
    s->vk->fn.CmdBindPipeline(s->cmd, VK_PIPELINE_BIND_POINT_COMPUTE, s->pipelines[1][sc]);
    s->vk->fn.CmdDispatch(s->cmd, (s->scale_hw[sc] + 15u) / 16u, (s->scale_hh[sc] + 15u) / 16u, 2);
    s->vk->fn.CmdPipelineBarrier(s->cmd, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
                                 VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, 0, 1, &mb, 0, NULL, 0, NULL);
    s->vk->fn.CmdBindPipeline(s->cmd, VK_PIPELINE_BIND_POINT_COMPUTE, s->pipelines[2][sc]);
    s->vk->fn.CmdDispatch(s->cmd, (s->scale_hw[sc] + 15u) / 16u, (s->scale_hh[sc] + 15u) / 16u, 1);
    s->vk->fn.CmdPipelineBarrier(s->cmd, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
                                 VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, 0, 1, &mb, 0, NULL, 0, NULL);
    const int active_h = pc.active_bottom - pc.active_top;
    const unsigned num_rows = active_h > 0 ? (unsigned)active_h : 1;
    s->vk->fn.CmdBindPipeline(s->cmd, VK_PIPELINE_BIND_POINT_COMPUTE, s->pipelines[3][sc]);
    s->vk->fn.CmdDispatch(s->cmd, 3u * num_rows, 1u, 1u);
    s->vk->fn.CmdPipelineBarrier(s->cmd, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
                                 VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, 0, 1, &mb, 0, NULL, 0, NULL);
}

static int record_frame(AdmVulkanState *s)
{
    VkCommandBufferBeginInfo bbi;
    memset(&bbi, 0, sizeof(bbi));
    bbi.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO;
    VkResult r = s->vk->fn.BeginCommandBuffer(s->cmd, &bbi);
    if (r != VK_SUCCESS) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "integer_adm_vulkan: vkBeginCommandBuffer: %s\n",
                 vmafx_vulkan_result_str(r));
        return -EIO;
    }
    for (int sc = 0; sc < ADM_NUM_SCALES; sc++)
        dispatch_scale(s, sc);
    VkMemoryBarrier host_barrier;
    memset(&host_barrier, 0, sizeof(host_barrier));
    host_barrier.sType = VK_STRUCTURE_TYPE_MEMORY_BARRIER;
    host_barrier.srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT;
    host_barrier.dstAccessMask = VK_ACCESS_HOST_READ_BIT;
    s->vk->fn.CmdPipelineBarrier(s->cmd, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT,
                                 VK_PIPELINE_STAGE_HOST_BIT, 0, 1, &host_barrier, 0, NULL, 0, NULL);
    r = s->vk->fn.EndCommandBuffer(s->cmd);
    if (r != VK_SUCCESS) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "integer_adm_vulkan: vkEndCommandBuffer: %s\n",
                 vmafx_vulkan_result_str(r));
        return -EIO;
    }
    return 0;
}

static void upload_planes(AdmVulkanState *s, VmafPicture *ref_pic, VmafPicture *dist_pic)
{
    const VkDeviceSize row_bytes = (VkDeviceSize)(((s->w + 3u) >> 2) * 4u);
    uint8_t *refm = (uint8_t *)s->src_ref.mapped;
    uint8_t *dism = (uint8_t *)s->src_dis.mapped;
    const uint8_t *refy = (const uint8_t *)ref_pic->data[0];
    const uint8_t *disy = (const uint8_t *)dist_pic->data[0];
    memset(refm, 0, (size_t)row_bytes * s->h);
    memset(dism, 0, (size_t)row_bytes * s->h);
    for (unsigned y = 0; y < s->h; y++) {
        const uint8_t *ref_row = refy + (size_t)y * ref_pic->stride[0];
        const uint8_t *dis_row = disy + (size_t)y * dist_pic->stride[0];
        uint8_t *ref_dst = refm + (size_t)y * row_bytes;
        uint8_t *dis_dst = dism + (size_t)y * row_bytes;
        for (unsigned x = 0; x < s->w; x++) {
            ref_dst[x] = ref_row[x];
            dis_dst[x] = dis_row[x];
        }
    }
}

static void clear_accumulators(AdmVulkanState *s)
{
    for (int sc = 0; sc < ADM_NUM_SCALES; sc++)
        memset(s->accum[sc].mapped, 0, (size_t)s->wg_count[sc] * 6 * 8);
}

static int submit_frame(AdmVulkanState *s)
{
    int err = record_frame(s);
    if (err)
        return err;

    VkResult r = s->vk->fn.ResetFences(s->vk->device, 1, &s->fence);
    if (r != VK_SUCCESS) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "integer_adm_vulkan: vkResetFences: %s\n",
                 vmafx_vulkan_result_str(r));
        return -EIO;
    }
    VkSubmitInfo si;
    memset(&si, 0, sizeof(si));
    si.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO;
    si.commandBufferCount = 1;
    si.pCommandBuffers = &s->cmd;
    const int lock_err = pthread_mutex_lock(&s->vk->queue_lock);
    if (lock_err) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "integer_adm_vulkan: queue lock: %s\n", strerror(lock_err));
        return -EIO;
    }
    r = s->vk->fn.QueueSubmit(s->vk->queue, 1, &si, s->fence);
    const int unlock_err = pthread_mutex_unlock(&s->vk->queue_lock);
    if (unlock_err) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "integer_adm_vulkan: queue unlock: %s\n",
                 strerror(unlock_err));
        return -EIO;
    }
    if (r != VK_SUCCESS) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "integer_adm_vulkan: vkQueueSubmit: %s\n",
                 vmafx_vulkan_result_str(r));
        return -EIO;
    }
    r = s->vk->fn.WaitForFences(s->vk->device, 1, &s->fence, VK_TRUE,
                                120ull * 1000ull * 1000ull * 1000ull);
    if (r != VK_SUCCESS) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "integer_adm_vulkan: fence wait: %s\n",
                 vmafx_vulkan_result_str(r));
        return -EIO;
    }
    return 0;
}

static void reduce_scores(AdmVulkanState *s, float num_scale[ADM_NUM_SCALES],
                          float den_scale[ADM_NUM_SCALES])
{
    int64_t csf_tot[ADM_NUM_SCALES][3], cm_tot[ADM_NUM_SCALES][3];
    uint64_t cm_u_tot[ADM_NUM_SCALES][3];
    for (int sc = 0; sc < ADM_NUM_SCALES; sc++) {
        const int64_t *acc = (const int64_t *)s->accum[sc].mapped;
        for (int b = 0; b < 3; b++) {
            int64_t c = 0;
            uint64_t m_u = 0;
            int64_t m = 0;
            for (uint32_t g = 0; g < s->wg_count[sc]; g++) {
                c += acc[g * 6 + b];
                if (sc == 0)
                    m_u += (uint64_t)acc[g * 6 + 3 + b];
                else
                    m += acc[g * 6 + 3 + b];
            }
            csf_tot[sc][b] = c;
            cm_u_tot[sc][b] = m_u;
            cm_tot[sc][b] = m;
        }
    }
    for (int sc = 0; sc < ADM_NUM_SCALES; sc++) {
        uint64_t cu[3];
        for (int b = 0; b < 3; b++)
            cu[b] = (uint64_t)csf_tot[sc][b];
        conclude_csf_den_host(cu, (int)s->scale_hh[sc], (int)s->scale_hw[sc], sc, &den_scale[sc]);
        conclude_cm_host(sc == 0 ? (const void *)cm_u_tot[sc] : (const void *)cm_tot[sc],
                         (int)s->scale_hh[sc], (int)s->scale_hw[sc], sc, &num_scale[sc]);
    }
}

static double sum_scores(AdmVulkanState *s, const float num_scale[ADM_NUM_SCALES],
                         const float den_scale[ADM_NUM_SCALES], double *num_out, double *den_out)
{
    double num = 0.0, den = 0.0;
    for (int sc = 0; sc < ADM_NUM_SCALES; sc++) {
        num += num_scale[sc];
        den += den_scale[sc];
    }
    const double numden_limit = 1e-10 * (double)((long long)s->w * s->h) / (1920.0 * 1080.0);
    if (num < numden_limit)
        num = 0.0;
    if (den < numden_limit)
        den = 0.0;
    *num_out = num;
    *den_out = den;
    return (den == 0.0) ? 1.0 : num / den;
}

static int emit_scores(AdmVulkanState *s, VmafFeatureCollector *feature_collector, unsigned index,
                       double score, double num, double den, const float num_scale[ADM_NUM_SCALES],
                       const float den_scale[ADM_NUM_SCALES])
{
    double scale_scores[ADM_NUM_SCALES];
    for (int sc = 0; sc < ADM_NUM_SCALES; sc++)
        scale_scores[sc] = (den_scale[sc] == 0.0f) ? 1.0 : (double)num_scale[sc] / den_scale[sc];

    /* Same name set the CPU twin files (minus the AIM/ADM3 atoms the draft
     * does not compute — they resolve to the CPU twin through the normal
     * twin resolution). Fixed static storage: the emit call copies from
     * these, and stack buffers would alias across the loops. */
    static const char *const value_names[] = {
        "VMAF_integer_feature_adm2_score",
        "integer_adm_scale0",
        "integer_adm_scale1",
        "integer_adm_scale2",
        "integer_adm_scale3",
        "integer_adm",
        "integer_adm_num",
        "integer_adm_den",
        "integer_adm_num_scale0",
        "integer_adm_den_scale0",
        "integer_adm_num_scale1",
        "integer_adm_den_scale1",
        "integer_adm_num_scale2",
        "integer_adm_den_scale2",
        "integer_adm_num_scale3",
        "integer_adm_den_scale3",
    };
    VmafNamedScore values[16];
    size_t value_count = 0;
    values[value_count++] = (VmafNamedScore){value_names[0], score};
    for (int sc = 0; sc < ADM_NUM_SCALES; sc++)
        values[value_count++] = (VmafNamedScore){value_names[1 + sc], scale_scores[sc]};
    if (s->debug) {
        values[value_count++] = (VmafNamedScore){value_names[5], score};
        values[value_count++] = (VmafNamedScore){value_names[6], num};
        values[value_count++] = (VmafNamedScore){value_names[7], den};
        for (int sc = 0; sc < ADM_NUM_SCALES; sc++) {
            values[value_count++] = (VmafNamedScore){value_names[8 + sc * 2], num_scale[sc]};
            values[value_count++] = (VmafNamedScore){value_names[9 + sc * 2], den_scale[sc]};
        }
    }

    return vmaf_feature_emit_finite_scores(feature_collector, s->feature_name_dict, "integer_adm",
                                           values, value_count, index);
}

static int extract(VmafFeatureExtractor *fex, VmafPicture *ref_pic, VmafPicture *ref_pic_90,
                   VmafPicture *dist_pic, VmafPicture *dist_pic_90, unsigned index,
                   VmafFeatureCollector *feature_collector)
{
    (void)ref_pic_90;
    (void)dist_pic_90;
    AdmVulkanState *s = fex->priv;

    upload_planes(s, ref_pic, dist_pic);
    clear_accumulators(s);
    const int err = submit_frame(s);
    if (err)
        return err;

    float num_scale[ADM_NUM_SCALES], den_scale[ADM_NUM_SCALES];
    reduce_scores(s, num_scale, den_scale);
    double num = 0.0, den = 0.0;
    const double score = sum_scores(s, num_scale, den_scale, &num, &den);
    return emit_scores(s, feature_collector, index, score, num, den, num_scale, den_scale);
}

/* ------------------------------------------------------------------ */
/* Registry struct                                                     */
/* ------------------------------------------------------------------ */

static const char *provided_features[] = {
    "VMAF_integer_feature_adm2_score",
    "integer_adm_scale0",
    "integer_adm_scale1",
    "integer_adm_scale2",
    "integer_adm_scale3",
    "integer_adm",
    "integer_adm_num",
    "integer_adm_den",
    "integer_adm_num_scale0",
    "integer_adm_den_scale0",
    "integer_adm_num_scale1",
    "integer_adm_den_scale1",
    "integer_adm_num_scale2",
    "integer_adm_den_scale2",
    "integer_adm_num_scale3",
    "integer_adm_den_scale3",
    NULL,
};

/* Model dispatch probes this before it selects the twin. A device that
 * cannot bind nine storage buffers or launch a 16x16 workgroup is not a
 * usable integer-ADM device; return -ENOTSUP so a model-selected context
 * falls back to the CPU twin instead of failing the model. A direct
 * vmaf_use_feature("adm_vulkan") never calls this hook and keeps the
 * backend's explicit -ENODEV from init(). */
static int vulkan_adm_limits_supported(const VmafVulkanState *vk)
{
    if (!vk)
        return 1;
    const VkPhysicalDeviceLimits *limits = &vk->props.limits;
    return limits->maxPerStageDescriptorStorageBuffers >= 9u &&
           limits->maxComputeWorkGroupInvocations >= 256u &&
           limits->maxComputeWorkGroupSize[0] >= 16u && limits->maxComputeWorkGroupSize[1] >= 16u;
}

static int check_context_vulkan(VmafFeatureExtractor *fex, enum VmafPixelFormat pix_fmt,
                                unsigned bpc, unsigned w, unsigned h)
{
    if (bpc != 8 || pix_fmt != VMAF_PIX_FMT_YUV420P)
        return -ENOTSUP;
    if (!vulkan_adm_limits_supported(fex->vulkan_state))
        return -ENOTSUP;
    if (adm_frame_size_check("integer_adm_vulkan", w, h))
        return -ENOTSUP;
    if (!fex->vulkan_state)
        return 0;

    /* Mirror the allocation-free geometry and device-limit checks init()
     * runs before create_work_buffers(), so a model-selected Vulkan twin
     * falls back to the CPU instead of keeping a device that cannot size the
     * frame. A direct adm_vulkan request still reaches init() for -ENODEV. */
    AdmVulkanState scratch = {0};
    scratch.vk = fex->vulkan_state;
    scratch.w = w;
    scratch.h = h;
    set_scale_geometry(&scratch, w, h);
    if (check_work_buffer_sizes(&scratch) || set_accum_geometry(&scratch))
        return -ENOTSUP;
    return 0;
}

// Registration struct consumed by core/src/feature/feature_extractor.cpp
// (via the fex-registry table); must retain external linkage.
// NOLINTNEXTLINE(misc-use-internal-linkage): cross-TU registry pattern — external linkage required (ADR-0278).
VmafFeatureExtractor vmaf_fex_integer_adm_vulkan = {
    .name = "adm_vulkan",
    .init = init,
    .extract = extract,
    .options = options,
    .close = close_fex,
    .priv_size = sizeof(AdmVulkanState),
    .provided_features = provided_features,
    .flags = VMAF_FEATURE_EXTRACTOR_VULKAN,
    .context_check = check_context_vulkan,
    .context_fallback_name = "adm",
    .chars =
        {
            .n_dispatches_per_frame = 16,
            .is_reduction_only = false,
            .min_useful_frame_area = 0,
            .dispatch_hint = VMAF_FEATURE_DISPATCH_DIRECT,
        },
};
