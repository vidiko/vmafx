/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/**
 *
 *  Copyright 2016-2025 Netflix, Inc.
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

#ifndef VMAF_SRC_PICTURE_POOL_H_
#define VMAF_SRC_PICTURE_POOL_H_

#include "picture.h"

#ifdef __cplusplus
extern "C" {
#endif

/**
 * @brief Configuration for a CPU-side picture pool.
 *
 * @var VmafPicturePoolConfig::pic_cnt  Number of pre-allocated picture slots.
 * @var VmafPicturePoolConfig::w        Picture width in pixels.
 * @var VmafPicturePoolConfig::h        Picture height in pixels.
 * @var VmafPicturePoolConfig::pix_fmt  Pixel format for all slots.
 * @var VmafPicturePoolConfig::bpc      Bits per component (8 or 10).
 */
/* NOLINTBEGIN(modernize-use-using): C header included by C and C++ translation units; C has no `using`. ADR-1138. */
typedef struct VmafPicturePoolConfig {
    unsigned pic_cnt;
    unsigned w;
    unsigned h;
    enum VmafPixelFormat pix_fmt;
    unsigned bpc;
    enum VmafPictureBufferType buf_type;
    int (*alloc_picture_callback)(VmafPicture *pic, void *cookie);
    int (*free_picture_callback)(VmafPicture *pic, void *cookie);
    int (*sync_picture_callback)(VmafPicture *pic, void *cookie);
    int (*attach_picture_callback)(VmafPicture *pic, unsigned idx, void *cookie);
    void *cookie;
} VmafPicturePoolConfig;
/* NOLINTEND(modernize-use-using) */

/** @brief Opaque CPU picture pool handle. */
/* NOLINTBEGIN(modernize-use-using): C header included by C and C++ translation units; C has no `using`. ADR-1138. */
typedef struct VmafPicturePool VmafPicturePool;
/* NOLINTEND(modernize-use-using) */

/**
 * @brief Allocate and initialise a picture pool.
 *
 * @param[out] pool  Receives the pool on success. On construction rollback failure,
 *                   the retained pool can only be passed to vmaf_picture_pool_close().
 * @param cfg        Pool configuration (copied by value).
 * @return 0 on success, negative errno on failure.
 */
int vmaf_picture_pool_init(VmafPicturePool **pool, VmafPicturePoolConfig cfg);

/**
 * @brief Destroy a picture pool and free all picture memory.
 *
 * Blocks until every fetched picture is back. While it blocks,
 * vmaf_picture_pool_fetch() hands out nothing: a blocked fetch wakes and a new
 * one returns at once, both with -EIO. After a successful return the pool is
 * freed and no call may use it. Release callbacks run without the pool lock.
 *
 * @param pool  Pool to close. After a callback error, retry close on
 *              this handle. Successfully released slots are not freed twice.
 * @return 0 on success, negative errno on failure.
 */
int vmaf_picture_pool_close(VmafPicturePool *pool);

/**
 * @brief Fetch the next available picture slot, blocking until one is free.
 *
 * The returned picture is reference-counted; the caller must call
 * vmaf_picture_unref() when done to return it to the pool.
 *
 * @param pool      Picture pool.
 * @param[out] pic  Populated with the fetched picture on success.
 * @return 0 on success, negative errno on failure.
 */
int vmaf_picture_pool_fetch(VmafPicturePool *pool, VmafPicture *pic);

#ifdef __cplusplus
}
#endif

#endif /* VMAF_SRC_PICTURE_POOL_H_ */
