/* Copyright 2026 luoye-cpu
 * SPDX-License-Identifier: EUPL-1.2
 */

/*
 * Loader-error contracts for the Vulkan integer ADM path (#3794).
 *
 * The two failures must stay distinct:
 *   - no loader at all: -ENOENT, so device-free runs may skip;
 *   - a loader that opens but does not export vkGetInstanceProcAddr: -EIO,
 *     so a broken installation fails instead of silently skipping.
 *
 * Each case runs in its own process because common.c keeps the loader state
 * sticky. The build defines VMAFX_VULKAN_LOADER_KIND per executable and, for
 * the broken case, VMAFX_VULKAN_LOADER_PATH as the fixture shared library.
 */

#include "test.h"

#include "libvmaf/libvmaf_vulkan.h"

#include "vulkan/common.h"

#include <errno.h>
#include <string.h>

#ifndef VMAFX_VULKAN_LOADER_KIND
#error "VMAFX_VULKAN_LOADER_KIND must be defined by the build"
#endif

static char *test_loader_failure(void)
{
    const char *kind = VMAFX_VULKAN_LOADER_KIND;
    mu_assert("VMAFX_VULKAN_LOADER_KIND is not set", kind);

    const char *loader = NULL;
    int expected = 0;
    if (!strcmp(kind, "missing")) {
        loader = "vmafx-no-such-vulkan-loader";
        expected = -ENOENT;
    } else if (!strcmp(kind, "broken")) {
#ifdef VMAFX_VULKAN_LOADER_PATH
        loader = VMAFX_VULKAN_LOADER_PATH;
        expected = -EIO;
#else
        return "VMAFX_VULKAN_LOADER_PATH is not set";
#endif
    } else {
        return "unknown VMAFX_VULKAN_LOADER_KIND";
    }

    vmafx_vulkan_loader_override_set(loader);

    VmafVulkanConfiguration cfg = {.device_index = -1, .flags = 0};
    VmafVulkanState *state = NULL;
    const int err = vmaf_vulkan_state_init(&state, cfg);
    mu_assert("loader failure returned the wrong errno", err == expected);
    mu_assert("loader failure must not return a state", state == NULL);
    return NULL;
}

char *run_tests(void)
{
    mu_run_test(test_loader_failure);
    return NULL;
}
