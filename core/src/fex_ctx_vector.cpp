/**
 *
 *  Copyright 2016-2026 Netflix, Inc.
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

/* C-compatible context ownership and pointer-array growth (ADR-0723).
 * Feature identity includes parsed options, including for backend twins
 * (ADR-0385; Research-2047). No C++ container owns the published array. */

// feature_extractor.h uses <atomic>; include it before the C-linkage header.
#include <atomic>
#include <cassert>
#include "fex_ctx_vector.h"
#include "fex_ctx_vector_internal.h"

#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <memory>

#include "feature/feature_name.h"
#include "log.h"

namespace
{

int feature_names_match(const VmafFeatureExtractor *a, const char *base_a,
                        const VmafFeatureExtractor *b, const char *base_b)
{
    using FeatureName = std::unique_ptr<char, decltype(&std::free)>;
    const FeatureName name_a(vmaf_feature_name_from_options(base_a, a->options, a->priv),
                             &std::free);
    if (!name_a)
        return -ENOMEM;
    const FeatureName name_b(vmaf_feature_name_from_options(base_b, b->options, b->priv),
                             &std::free);
    if (!name_b)
        return -ENOMEM;
    return strcmp(name_a.get(), name_b.get()) == 0;
}

int fex_option_value_equal(const VmafOption *opt, const void *a, const void *b)
{
    assert(opt);
    const uint8_t *pa = (const uint8_t *)a + opt->offset;
    const uint8_t *pb = (const uint8_t *)b + opt->offset;
    switch (opt->type) {
    case VMAF_OPT_TYPE_BOOL:
        return !memcmp(pa, pb, sizeof(bool));
    case VMAF_OPT_TYPE_INT:
        return !memcmp(pa, pb, sizeof(int));
    case VMAF_OPT_TYPE_DOUBLE:
        /* Option identity is the parsed configuration, not a numeric
         * tolerance: the same default or spelling must yield the same bits. */
        return !memcmp(pa, pb, sizeof(double));
    case VMAF_OPT_TYPE_STRING: {
        const char *sa = *(const char *const *)pa;
        const char *sb = *(const char *const *)pb;
        return (!sa && !sb) || (sa && sb && !strcmp(sa, sb));
    }
    default:
        return 0;
    }
}

int context_debug_state(const VmafFeatureExtractorContext *ctx, int *enabled, int *supported)
{
    assert(ctx);
    assert(enabled);
    assert(supported);
    *enabled = 0;
    *supported = 0;
    if (!ctx->fex || !ctx->fex->options || !ctx->fex->priv)
        return 0;
    for (const VmafOption *opt = ctx->fex->options; opt->name; ++opt) {
        if (strcmp(opt->name, "debug") != 0 || opt->type != VMAF_OPT_TYPE_BOOL)
            continue;
        bool debug = false;
        memcpy(&debug, static_cast<const uint8_t *>(ctx->fex->priv) + opt->offset, sizeof(debug));
        *enabled = debug ? 1 : 0;
        *supported = 1;
        return 0;
    }
    return 0;
}

int enable_context_debug(VmafFeatureExtractorContext *ctx)
{
    assert(ctx);
    int enabled = 0;
    int supported = 0;
    if (context_debug_state(ctx, &enabled, &supported))
        return -EINVAL;
    if (!supported)
        return -ENOTSUP;
    if (enabled)
        return 0;
    const int dict_err = vmaf_dictionary_set(&ctx->opts_dict, "debug", "true", 0);
    if (dict_err)
        return dict_err;
    for (const VmafOption *opt = ctx->fex->options; opt->name; ++opt) {
        if (strcmp(opt->name, "debug") != 0 || opt->type != VMAF_OPT_TYPE_BOOL)
            continue;
        return vmaf_option_set(opt, ctx->fex->priv, "true");
    }
    return -ENOTSUP;
}

int provided_features_overlap(const VmafFeatureExtractor *a, const VmafFeatureExtractor *b)
{
    if (!a->provided_features || !b->provided_features)
        return feature_names_match(a, a->name, b, b->name);

    // ADR-0385: preserve first shared feature wins, but compare emitted keys.
    // Different feature parameters have different collector slots (Research-2047).
    for (unsigned i = 0; a->provided_features[i]; i++) {
        for (unsigned j = 0; b->provided_features[j]; j++) {
            if (strcmp(a->provided_features[i], b->provided_features[j]) != 0)
                continue;
            const int result =
                feature_names_match(a, a->provided_features[i], b, b->provided_features[j]);
            if (result != 0)
                return result;
        }
    }
    return 0;
}

int grow_context_vector(RegisteredFeatureExtractors *rfe)
{
    const unsigned capacity = vmaf_next_fex_capacity(rfe->capacity);
    if (capacity == 0)
        return -ENOMEM;
    auto *contexts = static_cast<VmafFeatureExtractorContext **>(
        realloc(static_cast<void *>(rfe->fex_ctx), sizeof(*rfe->fex_ctx) * capacity));
    if (!contexts)
        return -ENOMEM;
    rfe->fex_ctx = contexts;
    rfe->capacity = capacity;
    for (unsigned i = rfe->cnt; i < rfe->capacity; i++)
        rfe->fex_ctx[i] = nullptr;
    return 0;
}

/* ADR-2056: two contexts with `debug` set that claim the same unsuffixed key
 * would write it twice ("cannot be overwritten" at the first frame). Refuse the
 * second at registration, naming the key. */
int refuse_debug_key_collision(const RegisteredFeatureExtractors *rfe,
                               const VmafFeatureExtractorContext *fex_ctx)
{
    const char *key = vmaf_feature_extractor_context_debug_key(fex_ctx);
    if (!key)
        return 0;
    for (unsigned i = 0; i < rfe->cnt; i++) {
        const char *other = vmaf_feature_extractor_context_debug_key(rfe->fex_ctx[i]);
        if (!other || strcmp(other, key) != 0)
            continue;
        vmaf_log(VMAF_LOG_LEVEL_ERROR,
                 "feature extractor \"%s\": a second instance with debug=true would file its "
                 "ratio under the key \"%s\", which instance \"%s\" already uses. The key is "
                 "never suffixed with the options (the Netflix tests read it), so only one "
                 "debug instance can run; set debug=false on the other.\n",
                 fex_ctx->fex->name, key, rfe->fex_ctx[i]->fex->name);
        return -EINVAL;
    }
    return 0;
}

/* Netflix/vmaf 33e5f0aca, ADR-2795: after no registered context duplicates
 * `fex_ctx`, offer it to each not yet initialized context of the same
 * extractor whose descriptor has a merge callback. Returns 1 when one absorbed
 * it, 0 when none did, or a negative errno. The name check keeps a C extractor
 * and its Rust twin, which share the callback, apart. */
int offer_merge(const RegisteredFeatureExtractors *rfe, VmafFeatureExtractorContext *fex_ctx)
{
    const VmafFeatureExtractor *incoming = fex_ctx->fex;
    if (!incoming->merge)
        return 0;
    for (unsigned i = 0; i < rfe->cnt; i++) {
        VmafFeatureExtractorContext *existing = rfe->fex_ctx[i];
        if (existing->is_initialized || existing->fex->merge != incoming->merge ||
            strcmp(existing->fex->name, incoming->name) != 0)
            continue;
        const int merged = incoming->merge(existing, fex_ctx);
        if (merged > 0) {
            vmaf_log(VMAF_LOG_LEVEL_DEBUG,
                     "feature extractor \"%s\" merged into a registered context\n", incoming->name);
        }
        if (merged != 0)
            return merged;
    }
    return 0;
}

void log_registered_context(const VmafFeatureExtractorContext *fex_ctx)
{
    const unsigned cnt = fex_ctx->opts_dict ? fex_ctx->opts_dict->cnt : 0u;
    vmaf_log(VMAF_LOG_LEVEL_DEBUG, "feature extractor \"%s\" registered with %u opts\n",
             fex_ctx->fex->name, cnt);
    for (unsigned i = 0; i < cnt; i++) {
        vmaf_log(VMAF_LOG_LEVEL_DEBUG, "%s: %s\n", fex_ctx->opts_dict->entry[i].key,
                 fex_ctx->opts_dict->entry[i].val);
    }
}

} // namespace

/* Compare the options a CPU twin actually parses, not the dictionaries the
 * model happened to spell out: an omitted ADM3 option and an explicit default
 * are the same configuration and must stay in one group. */
int vmaf_fex_effective_options_equal(const VmafFeatureExtractor *cpu, const VmafDictionary *a,
                                     const VmafDictionary *b)
{
    if (!cpu || !cpu->options || !cpu->priv_size)
        return !vmaf_dictionary_compare((VmafDictionary *)a, (VmafDictionary *)b);
    assert(cpu->options);
    assert(cpu->priv_size);

    uint8_t *pa = static_cast<uint8_t *>(calloc(1, cpu->priv_size));
    uint8_t *pb = static_cast<uint8_t *>(calloc(1, cpu->priv_size));
    if (!pa || !pb) {
        free(pa);
        free(pb);
        return -ENOMEM;
    }

    int equal = 1;
    for (unsigned i = 0; cpu->options[i].name && equal; i++) {
        const VmafOption *opt = &cpu->options[i];
        VmafDictionary *da = (VmafDictionary *)a;
        VmafDictionary *db = (VmafDictionary *)b;
        const VmafDictionaryEntry *ea = da ? vmaf_dictionary_get(&da, opt->name, 0) : nullptr;
        const VmafDictionaryEntry *eb = db ? vmaf_dictionary_get(&db, opt->name, 0) : nullptr;
        if (!ea && da && opt->alias)
            ea = vmaf_dictionary_get(&da, opt->alias, 0);
        if (!eb && db && opt->alias)
            eb = vmaf_dictionary_get(&db, opt->alias, 0);
        if (vmaf_option_set(opt, pa, ea ? ea->val : nullptr) ||
            vmaf_option_set(opt, pb, eb ? eb->val : nullptr) ||
            !fex_option_value_equal(opt, pa, pb))
            equal = 0;
    }

    free(pa);
    free(pb);
    return equal;
}

int feature_extractor_vector_init(RegisteredFeatureExtractors *rfe)
{
    if (!rfe)
        return -EINVAL;

    static constexpr unsigned kInitialCapacity = 8u;
    rfe->cnt = 0;
    rfe->capacity = kInitialCapacity;
    const size_t bytes = sizeof(*rfe->fex_ctx) * rfe->capacity;
    rfe->fex_ctx = static_cast<VmafFeatureExtractorContext **>(malloc(bytes));
    if (!rfe->fex_ctx)
        return -ENOMEM;
    memset(static_cast<void *>(rfe->fex_ctx), 0, bytes);
    return 0;
}

namespace
{

int provided_features_strict_superset(const VmafFeatureExtractor *incoming,
                                      const VmafFeatureExtractor *existing)
{
    assert(incoming);
    assert(existing);
    if (!incoming->provided_features || !existing->provided_features)
        return 0;

    unsigned incoming_count = 0;
    unsigned existing_count = 0;
    for (unsigned i = 0; incoming->provided_features[i]; i++)
        incoming_count++;
    for (unsigned i = 0; existing->provided_features[i]; i++)
        existing_count++;
    if (incoming_count <= existing_count)
        return 0;

    for (unsigned i = 0; existing->provided_features[i]; i++) {
        int found = 0;
        for (unsigned j = 0; incoming->provided_features[j]; j++) {
            if (strcmp(existing->provided_features[i], incoming->provided_features[j]) != 0)
                continue;
            const int match = feature_names_match(existing, existing->provided_features[i],
                                                  incoming, incoming->provided_features[j]);
            if (match < 0)
                return match;
            if (match > 0) {
                found = 1;
                break;
            }
        }
        if (!found)
            return 0;
    }
    return 1;
}

int cpu_replaces_gpu(const VmafFeatureExtractorContext *existing,
                     const VmafFeatureExtractorContext *incoming)
{
    assert(existing);
    assert(incoming);
    static constexpr unsigned kGpuMask = VMAF_FEATURE_EXTRACTOR_CUDA | VMAF_FEATURE_EXTRACTOR_SYCL |
                                         VMAF_FEATURE_EXTRACTOR_HIP | VMAF_FEATURE_EXTRACTOR_METAL |
                                         VMAF_FEATURE_EXTRACTOR_VULKAN;
    if ((incoming->fex->flags & kGpuMask) || !(existing->fex->flags & kGpuMask) ||
        existing->is_initialized || existing->close_required)
        return 0;

    int existing_debug = 0;
    int existing_debug_supported = 0;
    int incoming_debug = 0;
    int incoming_debug_supported = 0;
    if (context_debug_state(existing, &existing_debug, &existing_debug_supported) ||
        context_debug_state(incoming, &incoming_debug, &incoming_debug_supported))
        return -EINVAL;
    if (existing_debug && !incoming_debug_supported)
        return 0;

    return provided_features_strict_superset(incoming->fex, existing->fex);
}

/* Return 1 when the incoming context is covered by a provider that cannot be
 * replaced, 0 when every overlap is replaceable, or a negative errno. */
int collect_replacements(const RegisteredFeatureExtractors *rfe,
                         const VmafFeatureExtractorContext *incoming, unsigned *replace,
                         unsigned *replace_count, int *needs_debug)
{
    assert(rfe);
    assert(incoming);
    assert(replace || !rfe->cnt);
    assert(replace_count);
    assert(needs_debug);
    *replace_count = 0;
    *needs_debug = 0;
    for (unsigned i = 0; i < rfe->cnt; i++) {
        const int overlap = provided_features_overlap(rfe->fex_ctx[i]->fex, incoming->fex);
        if (overlap < 0)
            return overlap;
        if (!overlap)
            continue;
        const int replaces = cpu_replaces_gpu(rfe->fex_ctx[i], incoming);
        if (replaces < 0)
            return replaces;
        if (!replaces) {
            vmaf_log(VMAF_LOG_LEVEL_DEBUG,
                     "feature extractor \"%s\" skipped: provided features already covered "
                     "by registered extractor \"%s\"\n",
                     incoming->fex->name, rfe->fex_ctx[i]->fex->name);
            return 1;
        }
        int existing_debug = 0;
        int existing_debug_supported = 0;
        if (context_debug_state(rfe->fex_ctx[i], &existing_debug, &existing_debug_supported))
            existing_debug = 0;
        if (existing_debug)
            *needs_debug = 1;
        replace[(*replace_count)++] = i;
    }
    return 0;
}

int replacement_debug_key_collision(const RegisteredFeatureExtractors *rfe,
                                    const VmafFeatureExtractorContext *incoming,
                                    const unsigned *replace, unsigned replace_count,
                                    int needs_debug)
{
    assert(rfe);
    assert(incoming);
    assert(replace || !replace_count);
    const char *key = vmaf_feature_extractor_context_debug_key(incoming);
    if (!key && needs_debug)
        key = incoming->fex->unsuffixed_debug_key;
    if (!key)
        return 0;
    for (unsigned i = 0; i < rfe->cnt; i++) {
        int removed = 0;
        for (unsigned k = 0; k < replace_count; k++)
            removed |= replace[k] == i;
        if (removed)
            continue;
        const char *other = vmaf_feature_extractor_context_debug_key(rfe->fex_ctx[i]);
        if (other && !strcmp(other, key)) {
            vmaf_log(VMAF_LOG_LEVEL_ERROR,
                     "feature extractor \"%s\": replacement would file its debug ratio under "
                     "the key \"%s\", already used by \"%s\"\n",
                     incoming->fex->name, key, rfe->fex_ctx[i]->fex->name);
            return -EINVAL;
        }
    }
    return 0;
}

int remove_replacements(RegisteredFeatureExtractors *rfe,
                        const VmafFeatureExtractorContext *incoming, const unsigned *replace,
                        unsigned replace_count)
{
    assert(rfe);
    assert(incoming);
    assert(replace || !replace_count);
    for (unsigned k = replace_count; k > 0; k--) {
        const unsigned i = replace[k - 1];
        vmaf_log(VMAF_LOG_LEVEL_INFO,
                 "feature extractor \"%s\" replaces \"%s\": it covers every registered "
                 "output and adds the missing features\n",
                 incoming->fex->name, rfe->fex_ctx[i]->fex->name);
        const int err = vmaf_feature_extractor_context_destroy(rfe->fex_ctx[i]);
        if (err)
            return err;
        for (unsigned j = i; j + 1 < rfe->cnt; j++)
            rfe->fex_ctx[j] = rfe->fex_ctx[j + 1];
        rfe->fex_ctx[--rfe->cnt] = nullptr;
    }
    return 0;
}

int append_no_replacement(RegisteredFeatureExtractors *rfe, VmafFeatureExtractorContext *fex_ctx)
{
    assert(rfe);
    assert(fex_ctx);
    const int merged = offer_merge(rfe, fex_ctx);
    if (merged < 0)
        return merged;
    if (merged > 0)
        return vmaf_feature_extractor_context_destroy(fex_ctx);

    const int collision = refuse_debug_key_collision(rfe, fex_ctx);
    if (collision)
        return collision;

    if (rfe->cnt >= rfe->capacity) {
        const int err = grow_context_vector(rfe);
        if (err)
            return err;
    }
    log_registered_context(fex_ctx);
    rfe->fex_ctx[rfe->cnt++] = fex_ctx;
    return 0;
}

unsigned *replacement_indices(const RegisteredFeatureExtractors *rfe)
{
    if (!rfe->cnt)
        return nullptr;
    return static_cast<unsigned *>(malloc(sizeof(unsigned) * rfe->cnt));
}

} // namespace

int feature_extractor_vector_append(RegisteredFeatureExtractors *rfe,
                                    VmafFeatureExtractorContext *fex_ctx, uint64_t flags)
{
    if (!rfe || !fex_ctx)
        return -EINVAL;

    (void)flags;
    unsigned *replace = replacement_indices(rfe);
    if (rfe->cnt && !replace)
        return -ENOMEM;

    unsigned replace_count = 0;
    int needs_debug = 0;
    const int plan = collect_replacements(rfe, fex_ctx, replace, &replace_count, &needs_debug);
    if (plan < 0) {
        free(replace);
        return plan;
    }
    if (plan > 0) {
        free(replace);
        return vmaf_feature_extractor_context_destroy(fex_ctx);
    }
    if (!replace_count) {
        free(replace);
        return append_no_replacement(rfe, fex_ctx);
    }

    /* Every fallible check must finish before the first provider is destroyed;
     * a failure below leaves the registered vector untouched and the caller
     * still owns fex_ctx. */
    const int collision =
        replacement_debug_key_collision(rfe, fex_ctx, replace, replace_count, needs_debug);
    if (collision) {
        free(replace);
        return collision;
    }
    if (rfe->cnt - replace_count + 1 > rfe->capacity) {
        const int err = grow_context_vector(rfe);
        if (err) {
            free(replace);
            return err;
        }
    }

    if (needs_debug) {
        const int err = enable_context_debug(fex_ctx);
        if (err) {
            free(replace);
            return err;
        }
    }

    const int err = remove_replacements(rfe, fex_ctx, replace, replace_count);
    free(replace);
    if (err)
        return err;
    log_registered_context(fex_ctx);
    rfe->fex_ctx[rfe->cnt++] = fex_ctx;
    return 0;
}

int feature_extractor_vector_close(RegisteredFeatureExtractors *rfe)
{
    /* ADR-1336 prepare phase: retain the vector until every close succeeds. */
    if (!rfe)
        return -EINVAL;
    int first_err = 0;
    for (unsigned i = 0; i < rfe->cnt; i++) {
        VmafFeatureExtractorContext *ctx = rfe->fex_ctx[i];
        if (!ctx || ctx->is_closed || (!ctx->is_initialized && !ctx->close_required))
            continue;
        const int err = vmaf_feature_extractor_context_close(ctx);
        if (err && !first_err)
            first_err = err;
    }
    return first_err;
}

int feature_extractor_vector_destroy(RegisteredFeatureExtractors *rfe)
{
    if (!rfe)
        return -EINVAL;
    for (unsigned i = 0; i < rfe->cnt; i++) {
        const VmafFeatureExtractorContext *ctx = rfe->fex_ctx[i];
        if (ctx &&
            (ctx->close_required || (ctx->fex->close && ctx->is_initialized && !ctx->is_closed)))
            return -EBUSY;
    }
    for (unsigned i = 0; i < rfe->cnt; i++) {
        if (!rfe->fex_ctx[i])
            continue;
        const int err = vmaf_feature_extractor_context_destroy(rfe->fex_ctx[i]);
        if (err)
            return err;
        rfe->fex_ctx[i] = nullptr;
    }
    free(static_cast<void *>(rfe->fex_ctx));
    rfe->fex_ctx = nullptr;
    rfe->cnt = 0;
    rfe->capacity = 0;
    return 0;
}
