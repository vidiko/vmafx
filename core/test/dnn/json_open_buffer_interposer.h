/**
 *  Copyright 2026 Lusoris
 *  SPDX-License-Identifier: EUPL-1.2
 *
 *  Interposer for json_open_buffer() in the test_tiny_model_verify target.
 *  The target links test_pdjson_interposed_impl, a copy of pdjson.c compiled with
 *  -Djson_open_buffer=vmafx_test_real_json_open_buffer. test_tiny_model_verify.c
 *  defines json_open_buffer() for model_loader.c and forwards to that copy.
 */

#ifndef VMAF_TEST_DNN_JSON_OPEN_BUFFER_INTERPOSER_H_
#define VMAF_TEST_DNN_JSON_OPEN_BUFFER_INTERPOSER_H_

#include <stddef.h>

#include "pdjson.h"

void vmafx_test_real_json_open_buffer(json_stream *stream, const void *buffer, size_t size);

#endif /* VMAF_TEST_DNN_JSON_OPEN_BUFFER_INTERPOSER_H_ */
