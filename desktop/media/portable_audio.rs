//! Split interleaved little-endian PCM directly into three mono tracks.
//! No intermediate float buffers. Gated mic samples are never written to a draft.
use std::slice;

/// # Safety
/// input contains 4 * frames bytes, output contains 6 * frames writable bytes
/// and levels points to two writable f64s. Buffers may be unaligned except
/// levels and must not overlap.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn jaro_split(
    input: *const u8,
    output: *mut u8,
    levels: *mut f64,
    frames: usize,
    mute: bool,
) -> bool {
    if frames == 0 || frames > 48000 || input.is_null() || output.is_null() || levels.is_null() {
        return false;
    }
    let input = unsafe { slice::from_raw_parts(input, frames * 4) };
    let output = unsafe { slice::from_raw_parts_mut(output, frames * 6) };
    let levels = unsafe { slice::from_raw_parts_mut(levels, 2) };
    let (mix, sources) = output.split_at_mut(frames * 2);
    let (mic, system) = sources.split_at_mut(frames * 2);
    let mut energy = [0u64; 2];
    for (((pair, mixed), voice), call) in input
        .chunks_exact(4)
        .zip(mix.chunks_exact_mut(2))
        .zip(mic.chunks_exact_mut(2))
        .zip(system.chunks_exact_mut(2))
    {
        let m = if mute {
            0
        } else {
            i16::from_le_bytes([pair[0], pair[1]])
        };
        let s = i16::from_le_bytes([pair[2], pair[3]]);
        voice.copy_from_slice(&m.to_le_bytes());
        call.copy_from_slice(&s.to_le_bytes());
        let sum = i32::from(m) + i32::from(s);
        // Half-integers round to even, matching the existing editor and recovered drafts.
        let avg = (sum >> 1) + i32::from((sum & 3) == 3);
        mixed.copy_from_slice(&(avg as i16).to_le_bytes());
        energy[0] += i32::from(m).pow(2) as u64;
        energy[1] += i32::from(s).pow(2) as u64;
    }
    for (out, power) in levels.iter_mut().zip(energy) {
        *out = ((power as f64 / frames as f64).sqrt() * (5.0 / 32768.0)).min(1.0);
    }
    true
}

#[test]
fn signed_peaks_and_half_steps() {
    let mut input = Vec::new();
    for m in i16::MIN..=i16::MAX {
        input.extend(m.to_le_bytes());
        input.extend((m / 2).to_le_bytes());
    }
    for mute in [false, true] {
        for block in input.chunks(6400) {
            let n = block.len() / 4;
            let mut output = vec![0; n * 6];
            let mut levels = [0.; 2];
            assert!(unsafe {
                jaro_split(
                    block.as_ptr(),
                    output.as_mut_ptr(),
                    levels.as_mut_ptr(),
                    n,
                    mute,
                )
            });
            for (i, pair) in block.chunks_exact(4).enumerate() {
                let m = if mute {
                    0
                } else {
                    i16::from_le_bytes([pair[0], pair[1]])
                };
                let s = i16::from_le_bytes([pair[2], pair[3]]);
                let val = |idx: usize| i16::from_le_bytes([output[2 * idx], output[2 * idx + 1]]);
                assert_eq!(
                    val(i),
                    ((f32::from(m) + f32::from(s)) * 0.5).round_ties_even() as i16
                );
                assert_eq!((val(n + i), val(2 * n + i)), (m, s));
            }
            assert_eq!(levels[0] == 0., mute);
        }
    }
}
