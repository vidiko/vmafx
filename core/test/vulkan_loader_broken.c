/* Copyright 2026 luoye-cpu
 * SPDX-License-Identifier: EUPL-1.2
 */

/* A loadable shared library that deliberately does not export
 * vkGetInstanceProcAddr, so the broken-loader path is independent of the
 * host C library's soname. No symbol needs to be exported: the test only
 * requires LoadLibrary to succeed and GetProcAddress to miss. */

int vmafx_broken_vulkan_loader_fixture = 1;
