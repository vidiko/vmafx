// Copyright 2016-2026 Netflix, Inc.
// Copyright 2026 Lusoris
// SPDX-License-Identifier: BSD-2-Clause-Patent
//
// Port of the pooling of `core/src/feature/cambi.c`: the bounded Hoare
// quick-select (`quick_select_partition`, `quick_select`),
// `average_topk_elements`, `spatial_pooling`, `spatial_pooling_sparse`,
// `get_pixels_in_window` and `weight_scores_per_scale`, statement by
// statement. The selection order and the lanes of the sparse sum decide which
// elements the double sum adds in which order, so the C algorithm is
// reproduced, not replaced by a sort.

use crate::lut::SCALE_WEIGHTS;

/// `NUM_SCALES`.
pub const NUM_SCALES: usize = 5;

/// `quick_select_partition`: Hoare partition around `pivot`, larger values
/// first, every scan bounded by the span.
fn partition(arr: &mut [f32], i: &mut i32, j: &mut i32, pivot: f32) {
    let max_steps = *j - *i + 1;
    for _ in 0..max_steps {
        if *i > *j {
            break;
        }
        for _ in 0..max_steps {
            if !(*i <= *j && arr[*i as usize] > pivot) {
                break;
            }
            *i += 1;
        }
        for _ in 0..max_steps {
            if !(*i <= *j && arr[*j as usize] < pivot) {
                break;
            }
            *j -= 1;
        }
        if *i <= *j {
            arr.swap(*i as usize, *j as usize);
            *i += 1;
            *j -= 1;
        }
    }
}

/// `quick_select(arr, n, k)`: the `k` largest values to the front.
fn quick_select(arr: &mut [f32], n: i32, k: i32) {
    if n == k {
        return;
    }
    let mut left = 0;
    let mut right = n - 1;
    for _ in 0..n {
        if left >= right {
            break;
        }
        let pivot = arr[k as usize];
        let mut i = left;
        let mut j = right;
        partition(arr, &mut i, &mut j, pivot);
        if j < k {
            left = i;
        }
        if k < i {
            right = j;
        }
    }
}

/// `average_topk_elements`: double sum in index order, divided by the count.
fn average_topk(arr: &[f32], topk_elements: i32) -> f64 {
    let mut sum = 0.0_f64;
    for &v in &arr[..topk_elements as usize] {
        sum += f64::from(v);
    }
    sum / f64::from(topk_elements)
}

/// The element count and the top-k count both pooling functions derive.
fn pooling_counts(topk: f64, width: usize, height: usize) -> (i32, i32) {
    // C: int num_elements = height * width (unsigned product).
    let num_elements = (height as u32).wrapping_mul(width as u32) as i32;
    // C: clip(topk * num_elements, 1, num_elements): the double converts to the
    // int parameter by truncation.
    let raw = (topk * f64::from(num_elements)) as i32;
    let topk_num_elements = if raw < 1 {
        1
    } else if raw > num_elements {
        num_elements
    } else {
        raw
    };
    (num_elements, topk_num_elements)
}

/// Blocks of eight values between two checks: `SPARSE_RUN / SPARSE_LANES`.
const SPARSE_RUN_BLOCKS: usize = 128;

/// `spatial_pooling_sparse`: the top-k mean without a selection when no value
/// is negative or NaN and at most the top-k count are non-zero; `None` sends
/// the caller to [`spatial_pooling`]. Eight lanes, added up as in C, which
/// also stops after a run of [`SPARSE_RUN_BLOCKS`] that rules the path out.
fn spatial_pooling_sparse(c_values: &[f32], topk: f64, width: usize, height: usize) -> Option<f64> {
    let (num_elements, topk_num_elements) = pooling_counts(topk, width, height);
    let mut acc = [0.0_f64; 8];
    let mut nonzero = 0_u32;
    let mut bad = false;
    // C adds the tail to lane 0, after the full blocks.
    let (blocks, tail) = c_values[..num_elements as usize].as_chunks::<8>();
    for run in blocks.chunks(SPARSE_RUN_BLOCKS) {
        for block in run {
            for (lane, &v) in acc.iter_mut().zip(block) {
                *lane += f64::from(v);
                nonzero += u32::from(v != 0.0);
                bad |= v.is_nan() || v < 0.0;
            }
        }
        if bad || nonzero > topk_num_elements as u32 {
            return None;
        }
    }
    for &v in tail {
        acc[0] += f64::from(v);
        nonzero += u32::from(v != 0.0);
        bad |= v.is_nan() || v < 0.0;
    }
    if bad || nonzero > topk_num_elements as u32 {
        return None;
    }
    let sum = ((acc[0] + acc[1]) + (acc[2] + acc[3])) + ((acc[4] + acc[5]) + (acc[6] + acc[7]));
    Some(sum / f64::from(topk_num_elements))
}

/// The pooling step of `cambi_score`: the sparse path, else the selection.
pub fn pool_scale(c_values: &mut [f32], topk: f64, width: usize, height: usize) -> f64 {
    spatial_pooling_sparse(c_values, topk, width, height)
        .unwrap_or_else(|| spatial_pooling(c_values, topk, width, height))
}

/// `spatial_pooling`: the mean of the `topk` share of the largest c-values;
/// reorders `c_values[..width * height]`.
fn spatial_pooling(c_values: &mut [f32], topk: f64, width: usize, height: usize) -> f64 {
    let (num_elements, topk_num_elements) = pooling_counts(topk, width, height);
    let arr = &mut c_values[..num_elements as usize];
    quick_select(arr, num_elements, topk_num_elements);
    average_topk(arr, topk_num_elements)
}

/// `get_pixels_in_window`: `(2 * (w >> 1) + 1)^2` in `uint16_t`.
#[must_use]
pub const fn pixels_in_window(window_length: u16) -> u16 {
    let odd_length = (2 * (window_length as i32 >> 1) + 1) as u16;
    (odd_length as i32 * odd_length as i32) as u16
}

/// `weight_scores_per_scale`: `sum(score[s] * {16, 8, 4, 2, 1}[s]) / norm`.
#[must_use]
pub fn weight_scores(scores: &[f64; NUM_SCALES], normalization: u16) -> f64 {
    let mut score = 0.0_f64;
    for (s, w) in scores.iter().zip(SCALE_WEIGHTS) {
        score += s * f64::from(w);
    }
    score / f64::from(normalization)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn selects_the_largest() {
        let mut v = [3.0_f32, 9.0, 1.0, 7.0, 5.0, 2.0];
        let m = spatial_pooling(&mut v, 0.5, 6, 1);
        assert_eq!(m.to_bits(), ((9.0_f64 + 7.0 + 5.0) / 3.0).to_bits());
    }

    #[test]
    fn topk_at_least_one() {
        let mut v = [1.0_f32, 4.0];
        assert_eq!(
            spatial_pooling(&mut v, 0.0001, 2, 1).to_bits(),
            4.0_f64.to_bits()
        );
    }

    /// Values whose double sum rounds, 11 columns by 9 rows: 12 full blocks and
    /// a tail of 3; none is zero.
    fn inexact_values() -> Vec<f32> {
        (0..99_i32)
            .map(|i| (1.0 + (i as f32) / 97.0) * f32::powi(2.0, (i * 3) % 37))
            .collect()
    }

    #[test]
    fn sparse_sum_keeps_the_c_lanes() {
        let v = inexact_values();
        // The order the C loop writes out: element i in lane i % 8 for the 96
        // block elements, the tail in lane 0.
        let mut lanes = [0.0_f64; 8];
        for (i, &x) in v.iter().enumerate() {
            lanes[if i < 96 { i % 8 } else { 0 }] += f64::from(x);
        }
        let want = ((lanes[0] + lanes[1]) + (lanes[2] + lanes[3]))
            + ((lanes[4] + lanes[5]) + (lanes[6] + lanes[7]));
        let mut arr = v.clone();
        let got = pool_scale(&mut arr, 1.0, 11, 9);
        assert_eq!(got.to_bits(), (want / 99.0).to_bits());
        // `test_spatial_pooling_sparse_lane_order` of test_cambi.c expects the
        // same bits; another tail lane or lane order changes them.
        assert_eq!(got.to_bits(), 0x41f6_d9e1_08e3_9524);
        assert_eq!(arr, v, "the sparse path does not reorder");
        let in_order: f64 = v.iter().map(|&x| f64::from(x)).sum();
        assert_ne!(
            (want / 99.0).to_bits(),
            (in_order / 99.0).to_bits(),
            "the mean must depend on the order"
        );
    }

    /// 61 by 47 values: two full runs, a part of a third and a tail of 3.
    #[test]
    fn sparse_path_spans_runs() {
        let n = 61 * 47;
        assert!(n > 2 * 8 * SPARSE_RUN_BLOCKS && n % 8 == 3);
        let mut v: Vec<f32> = (0..n as i32)
            .map(|i| (i32::from(i % 5 == 0) * (i % 97 + 1)) as f32)
            .collect();
        // Whole numbers add up exactly in any order.
        let sum: f64 = v.iter().map(|&x| f64::from(x)).sum();
        let k = f64::from((0.6 * n as f64) as i32);
        assert_eq!(spatial_pooling_sparse(&v, 0.6, 61, 47), Some(sum / k));
        // Too many values in the first run, and one bad value in the last.
        assert_eq!(spatial_pooling_sparse(&v, 0.01, 61, 47), None);
        v[2700] = f32::NAN;
        assert_eq!(spatial_pooling_sparse(&v, 0.6, 61, 47), None);
    }

    #[test]
    fn sparse_path_limits() {
        // 3 non-zero values: taken at a count of 3, refused at a count of 2.
        let v = [3.0_f32, 0.0, 1.0, 7.0, 0.0, 0.0];
        assert_eq!(spatial_pooling_sparse(&v, 0.5, 6, 1), Some(11.0 / 3.0));
        assert_eq!(spatial_pooling_sparse(&v, 0.34, 6, 1), None);
        assert_eq!(pool_scale(&mut v.clone(), 0.34, 6, 1), 5.0);
        for bad in [-1.0_f32, f32::NAN] {
            let v = [bad, 0.0, 0.0, 0.0];
            assert_eq!(spatial_pooling_sparse(&v, 0.5, 4, 1), None);
        }
    }

    #[test]
    fn window_pixels() {
        assert_eq!(pixels_in_window(9), 81);
        assert_eq!(pixels_in_window(65), 4225);
        assert_eq!(pixels_in_window(64), 4225);
    }
}
