/* Copyright 2026 Lusoris
 * SPDX-License-Identifier: EUPL-1.2
 */

#include <atomic>
#include "fex_ctx_vector.h"
#include "fex_ctx_vector_internal.h"
#include "feature/feature_name.h"
#include "test.h"

#include <cerrno>
#include <climits>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <memory>

#ifdef FEX_VECTOR_ALLOC_TEST
namespace
{
unsigned name_calls;
unsigned fail_name_call;
const void *fail_grow_pointer;
} // namespace

// NOLINTNEXTLINE(bugprone-reserved-identifier,cert-dcl37-c,cert-dcl51-cpp) — ADR-0723; Research-2047: GNU link wrapping ABI.
extern "C" char *__real_vmaf_feature_name_from_options(const char *, const VmafOption *,
                                                       const void *);
// NOLINTNEXTLINE(bugprone-reserved-identifier,cert-dcl37-c,cert-dcl51-cpp) — ADR-0723; Research-2047: GNU link wrapping ABI.
extern "C" void *__real_realloc(void *, size_t);

/* Every `__wrap_*` below carries `__attribute__((visibility("default")))` on purpose:
 * the library builds `-fvisibility=hidden` and a `--wrap` interposer that a DSO has to
 * reach cannot be hidden. See the same note in test_fex_pool_growth.c, where icpx
 * rejected the hidden form outright. The attribute is written out directly on each wrapper
 * instead of via a macro because the Semgrep C/C++ parser fails on a macro before the
 * return type (issue 3252). */

// cppcheck-suppress unusedFunction
// The signature does not fit on one line once the visibility attribute is in it, so
// clang-format breaks after the return type and the identifier lands two lines
// below the marker. A begin/end band is used instead of a next-line marker
// because it survives any future reflow of this signature.
// NOLINTBEGIN(bugprone-reserved-identifier,cert-dcl37-c,cert-dcl51-cpp,misc-use-internal-linkage) — ADR-0723; Research-2047: GNU linker calls this entry point.
extern "C" __attribute__((visibility("default"))) char *
__wrap_vmaf_feature_name_from_options(const char *name, const VmafOption *opts, const void *obj)
{
    if (fail_name_call && ++name_calls == fail_name_call)
        return nullptr;
    return __real_vmaf_feature_name_from_options(name, opts, obj);
}
// NOLINTEND(bugprone-reserved-identifier,cert-dcl37-c,cert-dcl51-cpp,misc-use-internal-linkage)

// cppcheck-suppress unusedFunction
// NOLINTNEXTLINE(bugprone-reserved-identifier,cert-dcl37-c,cert-dcl51-cpp,misc-use-internal-linkage) — ADR-0723; Research-2047: GNU linker calls this entry point.
extern "C" __attribute__((visibility("default"))) void *__wrap_realloc(void *ptr, size_t bytes)
{
    if (fail_grow_pointer && ptr == fail_grow_pointer) {
        fail_grow_pointer = nullptr;
        return nullptr;
    }
    return __real_realloc(ptr, bytes);
}
#endif

/* The translation-unit-local fixtures and cases below sit in short anonymous
 * namespaces rather than one file-wide block: that is what gives them C++
 * internal linkage without any one brace scope outgrowing the 60-line budget
 * the repository applies to the whole tree (ADR-1142), the same shape the
 * SYCL extractors use. */
namespace
{

struct ContextDeleter {
    void operator()(VmafFeatureExtractorContext *ctx) const noexcept
    {
        (void)vmaf_feature_extractor_context_destroy(ctx);
    }
};
using Context = std::unique_ptr<VmafFeatureExtractorContext, ContextDeleter>;

class Vector
{
  public:
    ~Vector()
    {
        feature_extractor_vector_destroy(&entries_);
    }
    RegisteredFeatureExtractors &get() noexcept
    {
        return entries_;
    }

  private:
    RegisteredFeatureExtractors entries_{};
};

Context make_context(const VmafFeatureExtractor *fex, const char *key, const char *value)
{
    VmafDictionary *options = nullptr;
    if (key && vmaf_dictionary_set(&options, key, value, 0) != 0) {
        (void)vmaf_dictionary_free(&options);
        return {};
    }
    VmafFeatureExtractorContext *ctx = nullptr;
    if (vmaf_feature_extractor_context_create(&ctx, fex, options) != 0) {
        (void)vmaf_dictionary_free(&options);
        return {};
    }
    return Context(ctx);
}

int append_context(RegisteredFeatureExtractors *entries, Context ctx)
{
    if (!ctx)
        return -ENOMEM;
    auto *const raw = ctx.release();
    const int err = feature_extractor_vector_append(entries, raw, 0);
    if (err)
        ctx.reset(raw);
    return err;
}

/* VmafFeatureExtractor::provided_features is a legacy mutable
 * `const char **` field. The fixtures below are immutable static arrays, so
 * this adapter only removes the pointer-level const that the descriptor ABI
 * does not carry. Nothing writes through the returned view. */
const char **mutable_feature_names(const char *const *names)
{
    return const_cast<const char **>(names);
}

} // namespace

namespace
{

mu_message_t check_motion_pair(const char *first, const char *second, unsigned count,
                               bool twin = false, bool legacy = false,
                               const char *second_key = "motion_force_zero")
{
    const VmafFeatureExtractor *motion = vmaf_get_feature_extractor_by_name("motion");
    mu_assert("motion extractor missing", motion);
    const VmafFeatureExtractor a = *motion;
    VmafFeatureExtractor b = *motion;
    if (twin)
        b.name = "motion_mock_gpu";
    if (legacy)
        b.provided_features = nullptr;
    Vector vector;
    mu_assert("vector init failed", feature_extractor_vector_init(&vector.get()) == 0);
    auto first_ctx = make_context(&a, first ? "motion_force_zero" : nullptr, first);
    auto *const first_ptr = first_ctx.get();
    mu_assert("first append failed", append_context(&vector.get(), std::move(first_ctx)) == 0);
    mu_assert("second append failed",
              append_context(&vector.get(), make_context(&b, second_key, second)) == 0);
    mu_assert("option identity produced the wrong count", vector.get().cnt == count);
    mu_assert("first registration was not preserved", vector.get().fex_ctx[0] == first_ptr);
    return nullptr;
}

mu_message_t test_cpu_superset_replaces_gpu()
{
    const VmafFeatureExtractor *motion = vmaf_get_feature_extractor_by_name("motion");
    mu_assert("motion extractor missing", motion);

    static const char *const gpu_features[] = {"feature_a", nullptr};
    static const char *const cpu_features[] = {"feature_a", "feature_b", nullptr};
    VmafFeatureExtractor gpu = *motion;
    gpu.name = "motion_mock_gpu";
    gpu.flags = VMAF_FEATURE_EXTRACTOR_VULKAN;
    gpu.provided_features = mutable_feature_names(gpu_features);
    VmafFeatureExtractor cpu = *motion;
    cpu.name = "motion_mock_cpu";
    cpu.flags = 0;
    cpu.provided_features = mutable_feature_names(cpu_features);

    Vector vector;
    mu_assert("vector init failed", feature_extractor_vector_init(&vector.get()) == 0);
    auto gpu_ctx = make_context(&gpu, nullptr, nullptr);
    auto *const gpu_ptr = gpu_ctx.get();
    mu_assert("GPU append failed", append_context(&vector.get(), std::move(gpu_ctx)) == 0);
    auto cpu_ctx = make_context(&cpu, nullptr, nullptr);
    auto *const cpu_ptr = cpu_ctx.get();
    mu_assert("CPU append failed", append_context(&vector.get(), std::move(cpu_ctx)) == 0);
    mu_assert("superset CPU context must replace the GPU context", vector.get().cnt == 1);
    mu_assert("replacement pointer mismatch", vector.get().fex_ctx[0] == cpu_ptr);
    mu_assert("GPU context was not replaced", vector.get().fex_ctx[0] != gpu_ptr);
    return nullptr;
}

mu_message_t test_cpu_equal_feature_set_is_skipped()
{
    const VmafFeatureExtractor *motion = vmaf_get_feature_extractor_by_name("motion");
    mu_assert("motion extractor missing", motion);

    static const char *const features[] = {"feature_a", nullptr};
    VmafFeatureExtractor gpu = *motion;
    gpu.name = "motion_mock_gpu";
    gpu.flags = VMAF_FEATURE_EXTRACTOR_VULKAN;
    gpu.provided_features = mutable_feature_names(features);
    VmafFeatureExtractor cpu = *motion;
    cpu.name = "motion_mock_cpu";
    cpu.flags = 0;
    cpu.provided_features = mutable_feature_names(features);

    Vector vector;
    mu_assert("vector init failed", feature_extractor_vector_init(&vector.get()) == 0);
    auto gpu_ctx = make_context(&gpu, nullptr, nullptr);
    auto *const gpu_ptr = gpu_ctx.get();
    mu_assert("GPU append failed", append_context(&vector.get(), std::move(gpu_ctx)) == 0);
    mu_assert("equal CPU set must be skipped",
              append_context(&vector.get(), make_context(&cpu, nullptr, nullptr)) == 0);
    mu_assert("equal CPU set must not replace the GPU", vector.get().cnt == 1);
    mu_assert("GPU context must remain", vector.get().fex_ctx[0] == gpu_ptr);
    return nullptr;
}

mu_message_t test_initialized_gpu_is_not_replaced()
{
    const VmafFeatureExtractor *motion = vmaf_get_feature_extractor_by_name("motion");
    mu_assert("motion extractor missing", motion);

    static const char *const gpu_features[] = {"feature_a", nullptr};
    static const char *const cpu_features[] = {"feature_a", "feature_b", nullptr};
    VmafFeatureExtractor gpu = *motion;
    gpu.name = "motion_mock_gpu";
    gpu.flags = VMAF_FEATURE_EXTRACTOR_VULKAN;
    gpu.provided_features = mutable_feature_names(gpu_features);
    gpu.close = nullptr;
    VmafFeatureExtractor cpu = *motion;
    cpu.name = "motion_mock_cpu";
    cpu.flags = 0;
    cpu.provided_features = mutable_feature_names(cpu_features);

    Vector vector;
    mu_assert("vector init failed", feature_extractor_vector_init(&vector.get()) == 0);
    auto gpu_ctx = make_context(&gpu, nullptr, nullptr);
    auto *const gpu_ptr = gpu_ctx.get();
    gpu_ctx->is_initialized = true;
    mu_assert("GPU append failed", append_context(&vector.get(), std::move(gpu_ctx)) == 0);
    mu_assert("initialized GPU must not be replaced",
              append_context(&vector.get(), make_context(&cpu, nullptr, nullptr)) == 0);
    mu_assert("initialized GPU must remain", vector.get().cnt == 1);
    mu_assert("initialized GPU pointer mismatch", vector.get().fex_ctx[0] == gpu_ptr);
    return nullptr;
}

mu_message_t test_incoming_gpu_never_replaces_cpu()
{
    const VmafFeatureExtractor *motion = vmaf_get_feature_extractor_by_name("motion");
    mu_assert("motion extractor missing", motion);

    static const char *const cpu_features[] = {"feature_a", nullptr};
    static const char *const gpu_features[] = {"feature_a", "feature_b", nullptr};
    VmafFeatureExtractor cpu = *motion;
    cpu.name = "motion_mock_cpu";
    cpu.flags = 0;
    cpu.provided_features = mutable_feature_names(cpu_features);
    VmafFeatureExtractor gpu = *motion;
    gpu.name = "motion_mock_gpu";
    gpu.flags = VMAF_FEATURE_EXTRACTOR_VULKAN;
    gpu.provided_features = mutable_feature_names(gpu_features);

    Vector vector;
    mu_assert("vector init failed", feature_extractor_vector_init(&vector.get()) == 0);
    auto cpu_ctx = make_context(&cpu, nullptr, nullptr);
    auto *const cpu_ptr = cpu_ctx.get();
    mu_assert("CPU append failed", append_context(&vector.get(), std::move(cpu_ctx)) == 0);
    mu_assert("incoming GPU must not replace a CPU provider",
              append_context(&vector.get(), make_context(&gpu, nullptr, nullptr)) == 0);
    mu_assert("CPU provider must remain", vector.get().cnt == 1);
    mu_assert("CPU pointer mismatch", vector.get().fex_ctx[0] == cpu_ptr);
    return nullptr;
}

mu_message_t prepare_nonreplaceable_overlap(Vector &vector, VmafFeatureExtractor &gpu,
                                            VmafFeatureExtractor &other, VmafFeatureExtractor &cpu,
                                            const void **gpu_ptr, const void **other_ptr)
{
    const VmafFeatureExtractor *motion = vmaf_get_feature_extractor_by_name("motion");
    mu_assert("motion extractor missing", motion);

    static const char *const gpu_features[] = {"feature_a", nullptr};
    static const char *const other_features[] = {"feature_c", nullptr};
    static const char *const cpu_features[] = {"feature_a", "feature_b", "feature_c", nullptr};
    gpu = *motion;
    gpu.name = "motion_mock_gpu";
    gpu.flags = VMAF_FEATURE_EXTRACTOR_VULKAN;
    gpu.provided_features = mutable_feature_names(gpu_features);
    other = *motion;
    other.name = "motion_mock_other";
    other.flags = 0;
    other.provided_features = mutable_feature_names(other_features);
    cpu = *motion;
    cpu.name = "motion_mock_cpu";
    cpu.flags = 0;
    cpu.provided_features = mutable_feature_names(cpu_features);

    mu_assert("vector init failed", feature_extractor_vector_init(&vector.get()) == 0);
    auto gpu_ctx = make_context(&gpu, nullptr, nullptr);
    *gpu_ptr = gpu_ctx.get();
    mu_assert("GPU append failed", append_context(&vector.get(), std::move(gpu_ctx)) == 0);
    auto other_ctx = make_context(&other, nullptr, nullptr);
    *other_ptr = other_ctx.get();
    mu_assert("other append failed", append_context(&vector.get(), std::move(other_ctx)) == 0);
    return nullptr;
}

mu_message_t test_nonreplaceable_overlap_preserves_gpu()
{
    Vector vector;
    VmafFeatureExtractor gpu{};
    VmafFeatureExtractor other{};
    VmafFeatureExtractor cpu{};
    const void *gpu_ptr = nullptr;
    const void *other_ptr = nullptr;
    mu_assert_msg(prepare_nonreplaceable_overlap(vector, gpu, other, cpu, &gpu_ptr, &other_ptr));
    mu_assert("non-replaceable overlap must drop the incoming context",
              append_context(&vector.get(), make_context(&cpu, nullptr, nullptr)) == 0);
    mu_assert("both existing providers must remain", vector.get().cnt == 2);
    mu_assert("GPU must not be destroyed early", vector.get().fex_ctx[0] == gpu_ptr);
    mu_assert("other provider must remain", vector.get().fex_ctx[1] == other_ptr);
    return nullptr;
}

mu_message_t test_replacement_preserves_debug()
{
    const VmafFeatureExtractor *motion = vmaf_get_feature_extractor_by_name("motion");
    mu_assert("motion extractor missing", motion);

    static const char *const gpu_features[] = {"feature_a", nullptr};
    static const char *const cpu_features[] = {"feature_a", "feature_b", nullptr};
    VmafFeatureExtractor gpu = *motion;
    gpu.name = "motion_mock_gpu";
    gpu.flags = VMAF_FEATURE_EXTRACTOR_VULKAN;
    gpu.provided_features = mutable_feature_names(gpu_features);
    gpu.unsuffixed_debug_key = "feature_debug";
    VmafFeatureExtractor cpu = *motion;
    cpu.name = "motion_mock_cpu";
    cpu.flags = 0;
    cpu.provided_features = mutable_feature_names(cpu_features);
    cpu.unsuffixed_debug_key = "feature_debug";

    Vector vector;
    mu_assert("vector init failed", feature_extractor_vector_init(&vector.get()) == 0);
    auto gpu_ctx = make_context(&gpu, "debug", "true");
    mu_assert("debug GPU append failed", append_context(&vector.get(), std::move(gpu_ctx)) == 0);
    auto cpu_ctx = make_context(&cpu, nullptr, nullptr);
    auto *const cpu_ptr = cpu_ctx.get();
    mu_assert("debug CPU append failed", append_context(&vector.get(), std::move(cpu_ctx)) == 0);
    mu_assert("debug replacement pointer mismatch", vector.get().fex_ctx[0] == cpu_ptr);
    mu_assert("replacement must enable debug outputs",
              vmaf_feature_extractor_context_debug_key(vector.get().fex_ctx[0]) != nullptr);
    VmafDictionary *opts = vector.get().fex_ctx[0]->opts_dict;
    const VmafDictionaryEntry *entry = vmaf_dictionary_get(&opts, "debug", 0);
    mu_assert("replacement must store debug=true", entry && !strcmp(entry->val, "true"));
    return nullptr;
}

mu_message_t prepare_effective_option_dicts(const VmafFeatureExtractor **adm,
                                            VmafDictionary **explicit_default,
                                            VmafDictionary **different, VmafDictionary **alias)
{
    *adm = vmaf_get_feature_extractor_by_name("adm");
    mu_assert("adm extractor missing", *adm);
    mu_assert("explicit default option creation failed",
              vmaf_dictionary_set(explicit_default, "adm_enhn_gain_limit", "100", 0) == 0);
    mu_assert("different option creation failed",
              vmaf_dictionary_set(different, "adm_enhn_gain_limit", "1", 0) == 0);
    mu_assert("alias option creation failed", vmaf_dictionary_set(alias, "egl", "100", 0) == 0);
    return nullptr;
}

mu_message_t test_effective_options_group_defaults()
{
    const VmafFeatureExtractor *adm = nullptr;
    VmafDictionary *explicit_default = nullptr;
    VmafDictionary *different = nullptr;
    VmafDictionary *alias = nullptr;
    mu_assert_msg(prepare_effective_option_dicts(&adm, &explicit_default, &different, &alias));
    mu_assert("omitted and explicit default must compare equal",
              vmaf_fex_effective_options_equal(adm, nullptr, explicit_default) == 1);
    mu_assert("different option values must compare unequal",
              vmaf_fex_effective_options_equal(adm, nullptr, different) == 0);
    mu_assert("alias and canonical option must compare equal",
              vmaf_fex_effective_options_equal(adm, nullptr, alias) == 1);
    mu_assert("explicit default dictionary free failed",
              vmaf_dictionary_free(&explicit_default) == 0);
    mu_assert("different dictionary free failed", vmaf_dictionary_free(&different) == 0);
    mu_assert("alias dictionary free failed", vmaf_dictionary_free(&alias) == 0);
    return nullptr;
}

} // namespace

namespace
{

mu_message_t test_distinct_motion_options()
{
    return check_motion_pair("false", "true", 2);
}
mu_message_t test_explicit_default()
{
    return check_motion_pair(nullptr, "false", 1);
}
mu_message_t test_option_alias()
{
    return check_motion_pair("true", "true", 1, false, false, "force_0");
}
mu_message_t test_identical_custom_options()
{
    return check_motion_pair("true", "true", 1);
}
mu_message_t test_backend_twin()
{
    return check_motion_pair(nullptr, "false", 1, true);
}
mu_message_t test_distinct_backend_twin()
{
    return check_motion_pair("false", "true", 2, true);
}
mu_message_t test_legacy_default()
{
    return check_motion_pair(nullptr, "false", 1, false, true);
}
mu_message_t test_legacy_distinct()
{
    return check_motion_pair("false", "true", 2, false, true);
}
mu_message_t test_legacy_different_name()
{
    return check_motion_pair(nullptr, "false", 2, true, true);
}

mu_message_t test_capacity_arithmetic()
{
    mu_assert("zero capacity must not grow", vmaf_next_fex_capacity(0) == 0);
    mu_assert("initial capacity must double", vmaf_next_fex_capacity(8) == 16);
    mu_assert("unsigned overflow must fail", vmaf_next_fex_capacity(UINT_MAX / 2u + 1u) == 0);
    constexpr size_t byte_limit = (SIZE_MAX / sizeof(VmafFeatureExtractorContext *)) / 2u;
    constexpr unsigned limit = byte_limit < UINT_MAX / 2u ? byte_limit : UINT_MAX / 2u;
    mu_assert("last representable doubling must succeed",
              vmaf_next_fex_capacity(limit) == limit * 2u);
    mu_assert("first unrepresentable doubling must fail", vmaf_next_fex_capacity(limit + 1u) == 0);
    return nullptr;
}

unsigned vector_close_calls;

int vector_retry_init(VmafFeatureExtractor *, enum VmafPixelFormat, unsigned, unsigned, unsigned)
{
    return 0;
}

int vector_retry_close(VmafFeatureExtractor *)
{
    vector_close_calls++;
    return vector_close_calls == 1 ? -EIO : 0;
}

mu_message_t prepare_close_retry_vector(Vector &vector, VmafFeatureExtractor &fex)
{
    fex.name = "vector_close_retry";
    fex.init = vector_retry_init;
    fex.close = vector_retry_close;
    mu_assert("vector init failed", feature_extractor_vector_init(&vector.get()) == 0);
    auto ctx = make_context(&fex, nullptr, nullptr);
    mu_assert("context create failed", ctx);
    mu_assert("context init failed",
              vmaf_feature_extractor_context_init(ctx.get(), VMAF_PIX_FMT_YUV420P, 8, 64, 64) == 0);
    mu_assert("append failed", append_context(&vector.get(), std::move(ctx)) == 0);
    return nullptr;
}

mu_message_t test_close_failure_retains_vector_ownership()
{
    VmafFeatureExtractor fex{};
    Vector vector;
    mu_assert_msg(prepare_close_retry_vector(vector, fex));
    vector_close_calls = 0;
    mu_assert("first close reports the transient error",
              feature_extractor_vector_close(&vector.get()) == -EIO);
    mu_assert("destroy retains a vector with an unclosed owner",
              feature_extractor_vector_destroy(&vector.get()) == -EBUSY && vector.get().cnt == 1);
    mu_assert("close retry succeeds", feature_extractor_vector_close(&vector.get()) == 0);
    mu_assert("prepared vector commits", feature_extractor_vector_destroy(&vector.get()) == 0);
    mu_assert("commit clears vector storage",
              vector.get().fex_ctx == nullptr && vector.get().cnt == 0);
    return nullptr;
}

} // namespace

namespace
{

int append_motion_variant(RegisteredFeatureExtractors *entries, unsigned value)
{
    char option[16];
    if (snprintf(option, sizeof(option), "%u", value) < 0)
        return -EINVAL;
    const auto *motion = vmaf_get_feature_extractor_by_name("motion");
    if (!motion)
        return -EINVAL;
    return append_context(entries, make_context(motion, "motion_blend_offset", option));
}

bool unused_slots_clear(const RegisteredFeatureExtractors *entries)
{
    for (unsigned i = entries->cnt; i < entries->capacity; i++) {
        if (entries->fex_ctx[i])
            return false;
    }
    return true;
}

#ifdef FEX_VECTOR_ALLOC_TEST
bool vector_unchanged(const RegisteredFeatureExtractors *entries, const void *storage,
                      unsigned count, unsigned capacity)
{
    return entries->cnt == count && entries->capacity == capacity &&
           static_cast<const void *>(entries->fex_ctx) == storage;
}
#endif

mu_message_t test_native_growth()
{
    Vector vector;
    mu_assert("vector init failed", feature_extractor_vector_init(&vector.get()) == 0);
    mu_assert("first append failed", append_motion_variant(&vector.get(), 0) == 0);
    const auto *const first = vector.get().fex_ctx[0];
    for (unsigned i = 1; i < 17; i++)
        mu_assert("distinct append failed", append_motion_variant(&vector.get(), i) == 0);
    mu_assert("seventeen option variants must survive", vector.get().cnt == 17);
    mu_assert("growth must retain doubling", vector.get().capacity == 32);
    mu_assert("growth must preserve order", vector.get().fex_ctx[0] == first);
    mu_assert("unused slots must be null", unused_slots_clear(&vector.get()));
    return nullptr;
}

} // namespace

#ifdef FEX_VECTOR_ALLOC_TEST
namespace
{

mu_message_t check_retry(RegisteredFeatureExtractors *entries, Context incoming, unsigned count,
                         unsigned capacity)
{
    mu_assert("incoming ownership must permit retry",
              append_context(entries, std::move(incoming)) == 0);
    mu_assert("retry must append with expected capacity",
              entries->cnt == count && entries->capacity == capacity);
    return nullptr;
}

mu_message_t check_name_allocation_failure(unsigned failure)
{
    const auto *motion = vmaf_get_feature_extractor_by_name("motion");
    mu_assert("motion extractor missing", motion);
    Vector vector;
    mu_assert("vector init failed", feature_extractor_vector_init(&vector.get()) == 0);
    mu_assert("first append failed",
              append_context(&vector.get(), make_context(motion, nullptr, nullptr)) == 0);
    auto incoming = make_context(motion, "motion_force_zero", "true");
    mu_assert("incoming context creation failed", incoming);
    const void *const storage = static_cast<const void *>(vector.get().fex_ctx);
    name_calls = 0;
    fail_name_call = failure;
    const int err = feature_extractor_vector_append(&vector.get(), incoming.get(), 0);
    fail_name_call = 0;
    mu_assert("name allocation failure must return ENOMEM", err == -ENOMEM);
    mu_assert("name failure must preserve vector", vector_unchanged(&vector.get(), storage, 1, 8));
    return check_retry(&vector.get(), std::move(incoming), 2, 8);
}

mu_message_t test_first_name_allocation_failure()
{
    return check_name_allocation_failure(1);
}
mu_message_t test_second_name_allocation_failure()
{
    return check_name_allocation_failure(2);
}

} // namespace

namespace
{

mu_message_t test_growth_allocation_failure()
{
    Vector vector;
    mu_assert("vector init failed", feature_extractor_vector_init(&vector.get()) == 0);
    for (unsigned i = 0; i < 8; i++)
        mu_assert("initial append failed", append_motion_variant(&vector.get(), i) == 0);
    const auto *motion = vmaf_get_feature_extractor_by_name("motion");
    mu_assert("motion extractor missing", motion);
    auto incoming = make_context(motion, "motion_blend_offset", "8");
    mu_assert("incoming context creation failed", incoming);
    const void *const storage = static_cast<const void *>(vector.get().fex_ctx);
    fail_grow_pointer = storage;
    const int err = feature_extractor_vector_append(&vector.get(), incoming.get(), 0);
    const bool intercepted = fail_grow_pointer == nullptr;
    fail_grow_pointer = nullptr;
    mu_assert("growth allocation must be intercepted", intercepted);
    mu_assert("growth failure must return ENOMEM", err == -ENOMEM);
    mu_assert("growth failure must preserve vector",
              vector_unchanged(&vector.get(), storage, 8, 8));
    return check_retry(&vector.get(), std::move(incoming), 9, 16);
}

mu_message_t test_replacement_name_failure_preserves_gpu()
{
    const VmafFeatureExtractor *motion = vmaf_get_feature_extractor_by_name("motion");
    mu_assert("motion extractor missing", motion);
    static const char *const gpu_a_features[] = {"feature_a", nullptr};
    static const char *const gpu_c_features[] = {"feature_c", nullptr};
    static const char *const cpu_features[] = {"feature_a", "feature_b", "feature_c", "feature_d",
                                               nullptr};
    VmafFeatureExtractor gpu_a = *motion;
    gpu_a.name = "motion_mock_gpu_a";
    gpu_a.flags = VMAF_FEATURE_EXTRACTOR_VULKAN;
    gpu_a.provided_features = mutable_feature_names(gpu_a_features);
    VmafFeatureExtractor gpu_c = *motion;
    gpu_c.name = "motion_mock_gpu_c";
    gpu_c.flags = VMAF_FEATURE_EXTRACTOR_VULKAN;
    gpu_c.provided_features = mutable_feature_names(gpu_c_features);
    VmafFeatureExtractor cpu = *motion;
    cpu.name = "motion_mock_cpu";
    cpu.flags = 0;
    cpu.provided_features = mutable_feature_names(cpu_features);

    Vector vector;
    mu_assert("vector init failed", feature_extractor_vector_init(&vector.get()) == 0);
    auto gpu_a_ctx = make_context(&gpu_a, nullptr, nullptr);
    mu_assert("first GPU append failed", append_context(&vector.get(), std::move(gpu_a_ctx)) == 0);
    auto gpu_c_ctx = make_context(&gpu_c, nullptr, nullptr);
    mu_assert("second GPU append failed", append_context(&vector.get(), std::move(gpu_c_ctx)) == 0);
    const void *const storage = static_cast<const void *>(vector.get().fex_ctx);
    auto incoming = make_context(&cpu, nullptr, nullptr);
    mu_assert("incoming context creation failed", incoming);
    name_calls = 0;
    fail_name_call = 7;
    const int err = feature_extractor_vector_append(&vector.get(), incoming.get(), 0);
    fail_name_call = 0;
    mu_assert("replacement name failure must return ENOMEM", err == -ENOMEM);
    mu_assert("replacement name failure must preserve both GPUs",
              vector_unchanged(&vector.get(), storage, 2, 8));
    return check_retry(&vector.get(), std::move(incoming), 1, 8);
}
} // namespace
#endif

namespace
{

mu_message_t run_identity_option_tests()
{
    mu_run_test(test_distinct_motion_options);
    mu_run_test(test_explicit_default);
    mu_run_test(test_option_alias);
    mu_run_test(test_identical_custom_options);
    mu_run_test(test_backend_twin);
    mu_run_test(test_distinct_backend_twin);
    return nullptr;
}

mu_message_t run_identity_replacement_tests()
{
    mu_run_test(test_cpu_superset_replaces_gpu);
    mu_run_test(test_cpu_equal_feature_set_is_skipped);
    mu_run_test(test_initialized_gpu_is_not_replaced);
    mu_run_test(test_incoming_gpu_never_replaces_cpu);
    mu_run_test(test_nonreplaceable_overlap_preserves_gpu);
    mu_run_test(test_replacement_preserves_debug);
    mu_run_test(test_effective_options_group_defaults);
    return nullptr;
}

mu_message_t run_identity_tests()
{
    mu_message_t err = run_identity_option_tests();
    if (err)
        return err;
    return run_identity_replacement_tests();
}

mu_message_t run_legacy_and_growth_tests()
{
    mu_run_test(test_legacy_default);
    mu_run_test(test_legacy_distinct);
    mu_run_test(test_legacy_different_name);
    mu_run_test(test_capacity_arithmetic);
    mu_run_test(test_native_growth);
    mu_run_test(test_close_failure_retains_vector_ownership);
    return nullptr;
}

} // namespace

mu_message_t run_tests()
{
    mu_message_t err = run_identity_tests();
    if (err)
        return err;
    err = run_legacy_and_growth_tests();
    if (err)
        return err;
#ifdef FEX_VECTOR_ALLOC_TEST
    mu_run_test(test_first_name_allocation_failure);
    mu_run_test(test_second_name_allocation_failure);
    mu_run_test(test_growth_allocation_failure);
    mu_run_test(test_replacement_name_failure_preserves_gpu);
#endif
    return nullptr;
}
