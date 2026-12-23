/* Copyright 2026 luoye-cpu
 * SPDX-License-Identifier: EUPL-1.2
 */
#include "common.h"

#include "libvmaf/libvmaf_vulkan.h"
#include "libvmaf/vmaf_assert.h"

#include "log.h"

#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
#include "compat/path_utf8.h"
#include <windows.h>
#ifndef LOAD_LIBRARY_SEARCH_SYSTEM32
#define LOAD_LIBRARY_SEARCH_SYSTEM32 0x00000800
#endif
#else
#include <dlfcn.h>
#endif

/*
 * Dynamic loader + minimal bring-up. See common.h for the draft-scope
 * rationale (no SDK / volk / VMA, loader-only, shaderInt64 only).
 */

/* Loader-wide bootstrap only: vkGetInstanceProcAddr and vkCreateInstance.
 * Every state resolves its own instance/device table into VmafVulkanState.fn;
 * sharing resolved entry points across instances is not contractually safe. */
VmafxVulkanFn vmafx_vk;

static pthread_mutex_t g_loader_lock = PTHREAD_MUTEX_INITIALIZER;
static int g_loader_state; /* 0 uninitialised, 1 ready, negative errno */

#define VMAFX_VK_ENTRY_LIST(X)                                                                     \
    X(GetInstanceProcAddr)                                                                         \
    X(CreateInstance)                                                                              \
    X(DestroyInstance)                                                                             \
    X(EnumeratePhysicalDevices)                                                                    \
    X(GetPhysicalDeviceProperties)                                                                 \
    X(GetPhysicalDeviceFeatures)                                                                   \
    X(GetPhysicalDeviceQueueFamilyProperties)                                                      \
    X(GetPhysicalDeviceMemoryProperties)                                                           \
    X(EnumerateDeviceExtensionProperties)                                                          \
    X(CreateDevice)                                                                                \
    X(DestroyDevice)                                                                               \
    X(GetDeviceQueue)                                                                              \
    X(DeviceWaitIdle)                                                                              \
    X(CreateBuffer)                                                                                \
    X(DestroyBuffer)                                                                               \
    X(GetBufferMemoryRequirements)                                                                 \
    X(AllocateMemory)                                                                              \
    X(FreeMemory)                                                                                  \
    X(BindBufferMemory)                                                                            \
    X(MapMemory)                                                                                   \
    X(UnmapMemory)                                                                                 \
    X(CreateDescriptorSetLayout)                                                                   \
    X(DestroyDescriptorSetLayout)                                                                  \
    X(CreateDescriptorPool)                                                                        \
    X(DestroyDescriptorPool)                                                                       \
    X(AllocateDescriptorSets)                                                                      \
    X(UpdateDescriptorSets)                                                                        \
    X(CreateShaderModule)                                                                          \
    X(DestroyShaderModule)                                                                         \
    X(CreatePipelineLayout)                                                                        \
    X(DestroyPipelineLayout)                                                                       \
    X(CreateComputePipelines)                                                                      \
    X(DestroyPipeline)                                                                             \
    X(CreateCommandPool)                                                                           \
    X(DestroyCommandPool)                                                                          \
    X(AllocateCommandBuffers)                                                                      \
    X(FreeCommandBuffers)                                                                          \
    X(BeginCommandBuffer)                                                                          \
    X(EndCommandBuffer)                                                                            \
    X(ResetCommandBuffer)                                                                          \
    X(CmdBindPipeline)                                                                             \
    X(CmdBindDescriptorSets)                                                                       \
    X(CmdPushConstants)                                                                            \
    X(CmdDispatch)                                                                                 \
    X(CmdPipelineBarrier)                                                                          \
    X(QueueSubmit)                                                                                 \
    X(CreateFence)                                                                                 \
    X(DestroyFence)                                                                                \
    X(ResetFences)                                                                                 \
    X(WaitForFences)

static void *g_loader;
static const char *g_loader_name_override;

/* Private test seam: the loader-error tests choose a library without letting
 * the process environment choose what the shipped library loads. Call before
 * vmafx_vulkan_load(); the loader state is sticky afterwards. */
void vmafx_vulkan_loader_override_set(const char *name)
{
    g_loader_name_override = name && *name ? name : NULL;
}

/* Called with g_loader_lock held. Records the sticky failure, releases the
 * loader, and returns err so each caller can `return loader_fail(err)` without
 * a jump label. */
static int loader_fail(int err)
{
#ifdef _WIN32
    if (g_loader && !FreeLibrary((HMODULE)g_loader)) {
        const DWORD load_err = GetLastError();
        vmaf_log(VMAF_LOG_LEVEL_WARNING, "libvmaf[vulkan]: FreeLibrary: %lu\n",
                 (unsigned long)load_err);
    }
#else
    if (g_loader && dlclose(g_loader)) {
        const char *load_err = dlerror();
        vmaf_log(VMAF_LOG_LEVEL_WARNING, "libvmaf[vulkan]: dlclose: %s\n",
                 load_err ? load_err : "unknown error");
    }
#endif
    g_loader = NULL;
    memset(&vmafx_vk, 0, sizeof(vmafx_vk));
    g_loader_state = err;
    (void)pthread_mutex_unlock(&g_loader_lock);
    return err;
}

int vmafx_vulkan_load(void)
{
    int err = 0;
    const int lock_err = pthread_mutex_lock(&g_loader_lock);
    if (lock_err)
        return -lock_err;
    VMAF_ASSERT_DEBUG(g_loader_state != 1 || vmafx_vk.GetInstanceProcAddr != NULL);
    if (g_loader_state) {
        err = g_loader_state == 1 ? 0 : g_loader_state;
        (void)pthread_mutex_unlock(&g_loader_lock);
        return err;
    }

    const char *const override = g_loader_name_override;
#ifdef _WIN32
    if (override) {
        /* The override is a UTF-8 test-seam path; convert it through the
         * shared compat helper so a non-ASCII build directory resolves. */
        wchar_t *wide = malloc(VMAF_PATH_UTF8_MAX * sizeof(*wide));
        if (!wide)
            return loader_fail(-ENOMEM);
        if (vmaf_path_to_wide_utf8(override, wide, VMAF_PATH_UTF8_MAX) != 0) {
            free(wide);
            return loader_fail(-ENOENT);
        }
        g_loader = (void *)LoadLibraryExW(wide, NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
        free(wide);
    } else {
        g_loader = (void *)LoadLibraryExW(L"vulkan-1.dll", NULL, LOAD_LIBRARY_SEARCH_SYSTEM32);
    }
#else
    g_loader = dlopen(override ? override : "libvulkan.so.1", RTLD_LAZY | RTLD_LOCAL);
    if (!g_loader && !override)
        g_loader = dlopen("libvulkan.so.2", RTLD_LAZY | RTLD_LOCAL);
#endif
    if (!g_loader)
        return loader_fail(-ENOENT);

#ifdef _WIN32
    vmafx_vk.GetInstanceProcAddr = (PFN_vkGetInstanceProcAddr)(uintptr_t)GetProcAddress(
        (HMODULE)g_loader, "vkGetInstanceProcAddr");
#else
    vmafx_vk.GetInstanceProcAddr =
        (PFN_vkGetInstanceProcAddr)(uintptr_t)dlsym(g_loader, "vkGetInstanceProcAddr");
#endif
    if (!vmafx_vk.GetInstanceProcAddr) {
        /* The loader exists but cannot resolve its own bootstrap entry point:
         * this is a broken installation, not a missing device. Keep it
         * distinct from -ENOENT so device-free tests fail instead of skipping. */
        return loader_fail(-EIO);
    }

    /* First pass: vkCreateInstance only. Some installed loaders (observed
     * in the wild: a host with a miner-installed loader shim) resolve no
     * other entry point for a NULL instance, although the spec requires
     * instance-level trampolies to resolve there — so the rest of the
     * table is resolved by vmafx_vulkan_resolve() against the real instance
     * handle. */
    vmafx_vk.CreateInstance =
        (PFN_vkCreateInstance)(uintptr_t)vmafx_vk.GetInstanceProcAddr(NULL, "vkCreateInstance");
    if (!vmafx_vk.CreateInstance)
        return loader_fail(-ENOSYS);
    g_loader_state = 1;
    (void)pthread_mutex_unlock(&g_loader_lock);
    return 0;
}

int vmafx_vulkan_resolve(VmafVulkanState *s)
{
    if (!s || !s->instance)
        return -EINVAL;
    VMAF_ASSERT_DEBUG(vmafx_vk.GetInstanceProcAddr != NULL);

    /* Start from the loader bootstrap. Resolve every entry against this
     * state's instance; another state may use a different instance. */
    s->fn = vmafx_vk;
#define X(name)                                                                                    \
    if (strcmp(#name, "GetInstanceProcAddr") != 0) {                                               \
        void *p = (void *)(uintptr_t)vmafx_vk.GetInstanceProcAddr(s->instance, "vk" #name);        \
        if (p)                                                                                     \
            s->fn.name = (PFN_vk##name)(uintptr_t)p;                                               \
    }
    VMAFX_VK_ENTRY_LIST(X)
#undef X

    int missing = 0;
#define X(name)                                                                                    \
    if (strcmp(#name, "GetInstanceProcAddr") != 0 &&                                               \
        strcmp(#name, "EnumerateDeviceExtensionProperties") != 0 &&                                \
        strcmp(#name, "ResetCommandBuffer") != 0 && strcmp(#name, "FreeCommandBuffers") != 0 &&    \
        !s->fn.name)                                                                               \
        missing = 1;
    VMAFX_VK_ENTRY_LIST(X)
#undef X
    if (missing)
        return -ENOSYS;
    return 0;
}

const char *vmafx_vulkan_result_str(VkResult r)
{
    switch (r) {
    case VK_SUCCESS:
        return "VK_SUCCESS";
    case VK_ERROR_OUT_OF_HOST_MEMORY:
        return "VK_ERROR_OUT_OF_HOST_MEMORY";
    case VK_ERROR_OUT_OF_DEVICE_MEMORY:
        return "VK_ERROR_OUT_OF_DEVICE_MEMORY";
    case VK_ERROR_INITIALIZATION_FAILED:
        return "VK_ERROR_INITIALIZATION_FAILED";
    case VK_ERROR_DEVICE_LOST:
        return "VK_ERROR_DEVICE_LOST";
    case VK_ERROR_OUT_OF_POOL_MEMORY:
        return "VK_ERROR_OUT_OF_POOL_MEMORY";
    case VK_ERROR_FEATURE_NOT_PRESENT:
        return "VK_ERROR_FEATURE_NOT_PRESENT";
    case VK_ERROR_INCOMPATIBLE_DRIVER:
        return "VK_ERROR_INCOMPATIBLE_DRIVER";
    default:
        return "VK_ERROR_(other)";
    }
}

static int find_compute_queue(VmafVulkanState *s)
{
    uint32_t nq = 0;
    s->fn.GetPhysicalDeviceQueueFamilyProperties(s->physical_device, &nq, NULL);
    VkQueueFamilyProperties *qp = calloc(nq ? nq : 1, sizeof(*qp));
    if (!qp)
        return -ENOMEM;
    s->fn.GetPhysicalDeviceQueueFamilyProperties(s->physical_device, &nq, qp);
    int found = -1;
    for (uint32_t i = 0; i < nq; i++) {
        if (qp[i].queueFlags & VK_QUEUE_COMPUTE_BIT) {
            found = (int)i;
            break;
        }
    }
    free(qp);
    if (found < 0)
        return -ENODEV;
    s->compute_queue_family = (uint32_t)found;
    return 0;
}

static int pick_memory_types(VmafVulkanState *s)
{
    s->host_visible_mt = -1;
    s->device_local_mt = -1;
    for (uint32_t m = 0; m < s->memprops.memoryTypeCount; m++) {
        const VkMemoryType *t = &s->memprops.memoryTypes[m];
        if (s->host_visible_mt < 0 && (t->propertyFlags & VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT) &&
            (t->propertyFlags & VK_MEMORY_PROPERTY_HOST_COHERENT_BIT))
            s->host_visible_mt = (int32_t)m;
        if (s->device_local_mt < 0 && (t->propertyFlags & VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT))
            s->device_local_mt = (int32_t)m;
    }
    if (s->host_visible_mt < 0)
        return -ENODEV;
    return 0;
}

static int bring_up_instance(VmafVulkanState *s)
{
    VkApplicationInfo app;
    memset(&app, 0, sizeof(app));
    app.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO;
    app.pApplicationName = "libvmaf-vulkan";
    app.applicationVersion = 1;

    static const uint32_t want_api[] = {
        VK_MAKE_API_VERSION(0, 1, 3, 0),
        VK_MAKE_API_VERSION(0, 1, 1, 0),
        VK_MAKE_API_VERSION(0, 1, 0, 0),
    };
    VkInstanceCreateInfo ici;
    memset(&ici, 0, sizeof(ici));
    ici.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO;
    ici.pApplicationInfo = &app;
    VkResult r = VK_ERROR_INCOMPATIBLE_DRIVER;
    for (unsigned i = 0; i < 3; i++) {
        app.apiVersion = want_api[i];
        VkInstance instance = VK_NULL_HANDLE;
        r = vmafx_vk.CreateInstance(&ici, NULL, &instance);
        if (r == VK_SUCCESS) {
            s->instance = instance;
            return 0;
        }
    }
    vmaf_log(VMAF_LOG_LEVEL_ERROR, "libvmaf[vulkan]: vkCreateInstance: %s\n",
             vmafx_vulkan_result_str(r));
    return -EIO;
}

static int resolve_entry_table(VmafVulkanState *s)
{
    const int err = vmafx_vulkan_resolve(s);
    if (!err)
        return 0;
#define X(name)                                                                                    \
    do {                                                                                           \
        if (!s->fn.name && strcmp(#name, "GetInstanceProcAddr") != 0)                              \
            vmaf_log(VMAF_LOG_LEVEL_ERROR, "libvmaf[vulkan]: missing vk%s\n", #name);              \
    } while (0);
    VMAFX_VK_ENTRY_LIST(X)
#undef X
    vmaf_log(VMAF_LOG_LEVEL_ERROR,
             "libvmaf[vulkan]: instance resolves an incomplete entry table\n");
    return err;
}

static int select_physical_device(VmafVulkanState *s, int device_index)
{
    uint32_t np = 0;
    VkResult r = s->fn.EnumeratePhysicalDevices(s->instance, &np, NULL);
    if (r != VK_SUCCESS) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "libvmaf[vulkan]: vkEnumeratePhysicalDevices: %s\n",
                 vmafx_vulkan_result_str(r));
        return -EIO;
    }
    if (!np) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "libvmaf[vulkan]: no Vulkan physical devices\n");
        return -ENODEV;
    }
    VkPhysicalDevice *devs = calloc(np, sizeof(*devs));
    if (!devs)
        return -ENOMEM;
    r = s->fn.EnumeratePhysicalDevices(s->instance, &np, devs);
    if (r != VK_SUCCESS) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "libvmaf[vulkan]: vkEnumeratePhysicalDevices: %s\n",
                 vmafx_vulkan_result_str(r));
        free(devs);
        return -EIO;
    }

    /* Selection: explicit index, else discrete > integrated > anything. */
    if (device_index >= 0) {
        if ((uint32_t)device_index >= np) {
            vmaf_log(VMAF_LOG_LEVEL_ERROR,
                     "libvmaf[vulkan]: --vulkan_device %d out of range (%u device(s))\n",
                     device_index, np);
            free(devs);
            return -ENODEV;
        }
        s->physical_device = devs[device_index];
        s->device_index = device_index;
    } else {
        int best = -1, best_rank = -1;
        for (uint32_t i = 0; i < np; i++) {
            VkPhysicalDeviceProperties p;
            s->fn.GetPhysicalDeviceProperties(devs[i], &p);
            int rank = 0;
            if (p.deviceType == VK_PHYSICAL_DEVICE_TYPE_DISCRETE_GPU)
                rank = 2;
            else if (p.deviceType == VK_PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU)
                rank = 1;
            if (rank > best_rank) {
                best_rank = rank;
                best = (int)i;
            }
        }
        if (best < 0) {
            free(devs);
            return -ENODEV;
        }
        s->physical_device = devs[best];
        s->device_index = best;
    }
    free(devs);
    return 0;
}

static int require_shader_int64(VmafVulkanState *s)
{
    VkPhysicalDeviceFeatures feats;
    s->fn.GetPhysicalDeviceFeatures(s->physical_device, &feats);
    if (feats.shaderInt64)
        return 0;
    vmaf_log(VMAF_LOG_LEVEL_ERROR, "libvmaf[vulkan]: %s lacks shaderInt64\n", s->props.deviceName);
    return -ENODEV;
}

/* The integer ADM shader binds nine storage buffers and dispatches 16x16
 * invocations. Refuse a device before vkCreateDevice when its limits cannot
 * express that workgroup, instead of failing later in pipeline creation. */
static int require_compute_limits(const VmafVulkanState *s)
{
    const VkPhysicalDeviceLimits *limits = &s->props.limits;
    if (limits->maxPerStageDescriptorStorageBuffers < 9u) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR,
                 "libvmaf[vulkan]: %s supports %u storage buffers per stage, need 9\n",
                 s->props.deviceName, limits->maxPerStageDescriptorStorageBuffers);
        return -ENODEV;
    }
    if (limits->maxComputeWorkGroupInvocations < 256u || limits->maxComputeWorkGroupSize[0] < 16u ||
        limits->maxComputeWorkGroupSize[1] < 16u) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "libvmaf[vulkan]: %s cannot run a 16x16 compute workgroup\n",
                 s->props.deviceName);
        return -ENODEV;
    }
    return 0;
}

static int bring_up_device(VmafVulkanState *s)
{
    int err = find_compute_queue(s);
    if (err)
        return err;

    s->fn.GetPhysicalDeviceMemoryProperties(s->physical_device, &s->memprops);
    err = pick_memory_types(s);
    if (err)
        return err;

    float prio = 1.0f;
    VkDeviceQueueCreateInfo qci;
    memset(&qci, 0, sizeof(qci));
    qci.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO;
    qci.queueFamilyIndex = s->compute_queue_family;
    qci.queueCount = 1;
    qci.pQueuePriorities = &prio;

    VkPhysicalDeviceFeatures enabled;
    memset(&enabled, 0, sizeof(enabled));
    enabled.shaderInt64 = VK_TRUE;

    VkDeviceCreateInfo dci;
    memset(&dci, 0, sizeof(dci));
    dci.sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO;
    dci.queueCreateInfoCount = 1;
    dci.pQueueCreateInfos = &qci;
    dci.pEnabledFeatures = &enabled;
    VkDevice device = VK_NULL_HANDLE;
    const VkResult r = s->fn.CreateDevice(s->physical_device, &dci, NULL, &device);
    if (r != VK_SUCCESS) {
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "libvmaf[vulkan]: vkCreateDevice on %s: %s\n",
                 s->props.deviceName, vmafx_vulkan_result_str(r));
        return -EIO;
    }
    s->device = device;
    s->fn.GetDeviceQueue(s->device, s->compute_queue_family, 0, &s->queue);
    return 0;
}

static int release_partial_state(VmafVulkanState *s, int err)
{
    if (s) {
        if (s->device && s->fn.DestroyDevice)
            s->fn.DestroyDevice(s->device, NULL);
        if (s->instance && s->fn.DestroyInstance)
            s->fn.DestroyInstance(s->instance, NULL);
        (void)pthread_mutex_destroy(&s->queue_lock);
        free(s);
    }
    return err;
}

int vmafx_vulkan_state_create(VmafVulkanState **state, int device_index)
{
    if (!state)
        return -EINVAL;
    VMAF_ASSERT_DEBUG(*state == NULL);
    int err = vmafx_vulkan_load();
    if (err)
        return err;

    VmafVulkanState *s = calloc(1, sizeof(*s));
    if (!s)
        return -ENOMEM;
    const int mtx_err = pthread_mutex_init(&s->queue_lock, NULL);
    if (mtx_err) {
        free(s);
        return -mtx_err;
    }
    s->device_index = device_index;

    err = bring_up_instance(s);
    if (err)
        return release_partial_state(s, err);
    err = resolve_entry_table(s);
    if (err)
        return release_partial_state(s, err);
    err = select_physical_device(s, device_index);
    if (err)
        return release_partial_state(s, err);
    s->fn.GetPhysicalDeviceProperties(s->physical_device, &s->props);
    s->vendor_id = s->props.vendorID;
    s->device_id = s->props.deviceID;
    s->api_version = s->props.apiVersion;
    err = require_shader_int64(s);
    if (err)
        return release_partial_state(s, err);
    err = require_compute_limits(s);
    if (err)
        return release_partial_state(s, err);
    err = bring_up_device(s);
    if (err)
        return release_partial_state(s, err);

    *state = s;
    return 0;
}

int vmafx_vulkan_state_destroy(VmafVulkanState *s)
{
    if (!s)
        return -EINVAL;
    VMAF_ASSERT_DEBUG(s->device == VK_NULL_HANDLE || s->fn.DeviceWaitIdle != NULL);
    if (s->device) {
        const int lock_err = pthread_mutex_lock(&s->queue_lock);
        if (lock_err) {
            vmaf_log(VMAF_LOG_LEVEL_ERROR, "libvmaf[vulkan]: queue lock: %s\n", strerror(lock_err));
        } else {
            const VkResult r = s->fn.DeviceWaitIdle(s->device);
            if (r != VK_SUCCESS)
                vmaf_log(VMAF_LOG_LEVEL_ERROR, "libvmaf[vulkan]: vkDeviceWaitIdle: %s\n",
                         vmafx_vulkan_result_str(r));
            const int unlock_err = pthread_mutex_unlock(&s->queue_lock);
            if (unlock_err)
                vmaf_log(VMAF_LOG_LEVEL_ERROR, "libvmaf[vulkan]: queue unlock: %s\n",
                         strerror(unlock_err));
        }
    }
    if (s->device)
        s->fn.DestroyDevice(s->device, NULL);
    if (s->instance)
        s->fn.DestroyInstance(s->instance, NULL);
    const int mtx_err = pthread_mutex_destroy(&s->queue_lock);
    if (mtx_err)
        vmaf_log(VMAF_LOG_LEVEL_ERROR, "libvmaf[vulkan]: queue destroy: %s\n", strerror(mtx_err));
    free(s);
    return 0;
}

static int memory_type_can_hold(const VmafVulkanState *s, uint32_t m, VkDeviceSize size)
{
    const VkMemoryType *type = &s->memprops.memoryTypes[m];
    return type->heapIndex < s->memprops.memoryHeapCount &&
           size <= s->memprops.memoryHeaps[type->heapIndex].size;
}

static uint32_t choose_buffer_memory_type(const VmafVulkanState *s, int host_visible,
                                          VkMemoryRequirements mr)
{
    uint32_t mtype = 0xffffffff;
    const int32_t want = host_visible ? s->host_visible_mt : s->device_local_mt;
    for (uint32_t m = 0; m < s->memprops.memoryTypeCount; m++) {
        if (!(mr.memoryTypeBits & (1u << m)))
            continue;
        if (want >= 0 && (uint32_t)want == m && memory_type_can_hold(s, m, mr.size))
            return m;
        const VkMemoryPropertyFlags flags = s->memprops.memoryTypes[m].propertyFlags;
        if (want < 0 && host_visible &&
            (flags &
             (VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT)) ==
                (VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT) &&
            memory_type_can_hold(s, m, mr.size))
            return m;
        if (want < 0 && !host_visible && (flags & VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT) &&
            memory_type_can_hold(s, m, mr.size))
            return m;
    }
    return mtype;
}

static VkResult map_buffer_memory(VmafVulkanState *s, VkDeviceMemory mem, VkDeviceSize size,
                                  void **mapped)
{
    void *p = NULL;
    const VkResult r = s->fn.MapMemory(s->device, mem, 0, size, 0, &p);
    if (r != VK_SUCCESS)
        return r;
    *mapped = p;
    memset(p, 0, (size_t)size);
    return VK_SUCCESS;
}

int vmafx_vulkan_create_buffer(VmafVulkanState *s, VkDeviceSize size, int host_visible,
                               VmafxVulkanBuffer *out)
{
    if (!s || !out || !size)
        return -EINVAL;

    memset(out, 0, sizeof(*out));
    VkBuffer buf = VK_NULL_HANDLE;
    VkDeviceMemory mem = VK_NULL_HANDLE;
    void *mapped = NULL;
    VkBufferCreateInfo bci;
    memset(&bci, 0, sizeof(bci));
    bci.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO;
    bci.size = size;
    bci.usage = VK_BUFFER_USAGE_STORAGE_BUFFER_BIT | VK_BUFFER_USAGE_TRANSFER_DST_BIT;
    bci.sharingMode = VK_SHARING_MODE_EXCLUSIVE;
    VkResult r = s->fn.CreateBuffer(s->device, &bci, NULL, &buf);
    if (r != VK_SUCCESS)
        return -ENOMEM;

    VkMemoryRequirements mr;
    s->fn.GetBufferMemoryRequirements(s->device, buf, &mr);
    const uint32_t mtype = choose_buffer_memory_type(s, host_visible, mr);
    if (mtype == 0xffffffff) {
        s->fn.DestroyBuffer(s->device, buf, NULL);
        return -ENODEV;
    }

    VkMemoryAllocateInfo mai;
    memset(&mai, 0, sizeof(mai));
    mai.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO;
    mai.allocationSize = mr.size;
    mai.memoryTypeIndex = mtype;
    r = s->fn.AllocateMemory(s->device, &mai, NULL, &mem);
    if (r != VK_SUCCESS) {
        s->fn.DestroyBuffer(s->device, buf, NULL);
        return -ENOMEM;
    }
    r = s->fn.BindBufferMemory(s->device, buf, mem, 0);
    if (r == VK_SUCCESS && host_visible)
        r = map_buffer_memory(s, mem, mr.size, &mapped);
    if (r != VK_SUCCESS) {
        if (mapped)
            s->fn.UnmapMemory(s->device, mem);
        s->fn.FreeMemory(s->device, mem, NULL);
        s->fn.DestroyBuffer(s->device, buf, NULL);
        return -ENOMEM;
    }
    /* Descriptor ranges with VK_WHOLE_SIZE cover the requested buffer size,
     * not the driver's padded allocation. Keep this as the value callers
     * compare against maxStorageBufferRange; mr.size may be larger. */
    out->buf = buf;
    out->mem = mem;
    out->mapped = mapped;
    out->size = size;
    return 0;
}

void vmafx_vulkan_destroy_buffer(VmafVulkanState *s, VmafxVulkanBuffer *b)
{
    if (!s || !b)
        return;
    if (b->mapped)
        s->fn.UnmapMemory(s->device, b->mem);
    if (b->mem)
        s->fn.FreeMemory(s->device, b->mem, NULL);
    if (b->buf)
        s->fn.DestroyBuffer(s->device, b->buf, NULL);
    memset(b, 0, sizeof(*b));
}

/*
 * Public API wrappers (libvmaf/libvmaf_vulkan.h). The import hook
 * (vmaf_vulkan_import_state) lives in libvmaf.c beside the other
 * backends' imports — it needs VmafContext field access, the same
 * convention as the CUDA / SYCL / HIP / Metal twins.
 */

int vmaf_vulkan_available(void)
{
    return 1;
}

int vmaf_vulkan_state_init(VmafVulkanState **out, VmafVulkanConfiguration cfg)
{
    if (!out)
        return -EINVAL;
    *out = NULL;
    if (cfg.flags)
        return -EINVAL;
    return vmafx_vulkan_state_create(out, cfg.device_index);
}

void vmaf_vulkan_state_free(VmafVulkanState **state)
{
    if (!state || !*state)
        return;
    (void)vmafx_vulkan_state_destroy(*state);
    *state = NULL;
}
