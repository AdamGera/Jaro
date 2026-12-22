//! Assign a batch of word spans directly from Nemotron's eight probabilities per frame.
//! No dense copy of the rolling audio history and no per-word interpreter callbacks.
type Frame = [f32; 8];

#[repr(C)]
pub struct Block {
    start: i64,
    len: usize,
    frames: *const Frame,
}

fn winner(scores: Frame, previous: u8) -> u8 {
    let mut best = 0;
    for index in 1..8 {
        if scores[index] > scores[best] {
            best = index;
        }
    }
    if scores[best] == 0.0 {
        0
    } else if previous > 0 && scores[previous as usize - 1] >= scores[best] * 0.9 {
        previous
    } else {
        best as u8 + 1
    }
}

/// # Safety
/// Pass aligned, live arrays with the stated lengths. Blocks must reference contiguous
/// rows of eight f32 values. Output must be writable and disjoint from all inputs.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn jaro_assign_speakers(
    blocks: *const Block,
    count: usize,
    spans: *const [i64; 2],
    words: usize,
    mut previous: u8,
    output: *mut u8,
) -> bool {
    if previous > 8
        || count > 65536
        || words > 1_000_000
        || blocks.is_null()
        || spans.is_null()
        || output.is_null()
    {
        return false;
    }
    let blocks = unsafe { std::slice::from_raw_parts(blocks, count) };
    let spans = unsafe { std::slice::from_raw_parts(spans, words) };
    let output = unsafe { std::slice::from_raw_parts_mut(output, words) };
    if blocks
        .iter()
        .any(|b| b.frames.is_null() || b.len > 10_000_000)
        || blocks.windows(2).any(|w| w[1].start < w[0].start)
    {
        return false;
    }
    let mut cursor = 0;
    let mut last = 0;
    for (&[start, end], result) in spans.iter().zip(output) {
        if start < 0 || end <= start {
            *result = 0;
            continue;
        }
        if start < last {
            cursor = 0;
        }
        last = start;
        while cursor < count
            && blocks[cursor]
                .start
                .saturating_add(blocks[cursor].len as i64)
                <= start
        {
            cursor += 1;
        }
        let mut scores = [0.0; 8];
        for block in &blocks[cursor..] {
            if block.start >= end {
                break;
            }
            let left = start.saturating_sub(block.start).max(0) as usize;
            let right = block.len.min(end.saturating_sub(block.start) as usize);
            if left >= right {
                continue;
            }
            let frames = unsafe { std::slice::from_raw_parts(block.frames, block.len) };
            // Keep per-block rounding identical to the NumPy source fallback.
            let mut group = [0.0; 8];
            for row in &frames[left..right] {
                for (sum, &p) in group.iter_mut().zip(row) {
                    if p > 0.5 {
                        *sum += p;
                    }
                }
            }
            for (sum, p) in scores.iter_mut().zip(group) {
                *sum += p;
            }
        }
        *result = winner(scores, previous);
        if *result != 0 {
            previous = *result;
        }
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quick_turns_gaps_overlaps_and_reordered_anchors() {
        let mut frames = [[0.0; 8]; 6];
        frames[0][0] = 1.0;
        frames[1][1] = 1.0;
        frames[2][1] = 0.91;
        frames[2][2] = 1.0;
        frames[3][3] = 0.5;
        frames[4][7] = 0.8;
        frames[5][0] = 0.9;
        let blocks = [
            Block {
                start: 12,
                len: 3,
                frames: frames.as_ptr(),
            },
            Block {
                start: 15,
                len: 3,
                frames: frames[3..].as_ptr(),
            },
        ];
        let spans = [
            [12, 13],
            [13, 14],
            [14, 15],
            [15, 16],
            [-1, 0],
            [16, 17],
            [17, 18],
            [12, 16],
            [20, 21],
        ];
        let mut labels = [0; 9];
        assert!(unsafe {
            jaro_assign_speakers(
                blocks.as_ptr(),
                2,
                spans.as_ptr(),
                9,
                0,
                labels.as_mut_ptr(),
            )
        });
        assert_eq!(labels, [1, 2, 2, 0, 0, 8, 1, 2, 0]);
    }

    #[test]
    fn reject_invalid_previous_and_keep_first_on_exact_tie() {
        assert_eq!(winner([1.0; 8], 0), 1);
        assert_eq!(winner([1.0; 8], 8), 8);
        assert!(!unsafe {
            jaro_assign_speakers([].as_ptr(), 0, [].as_ptr(), 0, 9, [].as_mut_ptr())
        });
    }
}
