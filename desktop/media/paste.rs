//! Convert only Jaro WaveSink's private 48 kHz mono PCM format. The optional
//! paste payload must have no metadata or references to the original file.
mod screen_terms;
mod markup;
use std::{fs::File, io::Read, os::fd::FromRawFd};

const HEADER: usize = 44;
const MAX: usize = 20 * 1024 * 1024;
const RADIUS: usize = 24;

fn header(rate: u32, bytes: u32) -> [u8; HEADER] {
    let mut h = [0; HEADER];
    h[..4].copy_from_slice(b"RIFF");
    h[4..8].copy_from_slice(&(36 + bytes).to_le_bytes());
    h[8..24].copy_from_slice(b"WAVEfmt \x10\0\0\0\x01\0\x01\0");
    h[24..28].copy_from_slice(&rate.to_le_bytes());
    h[28..32].copy_from_slice(&(rate * 2).to_le_bytes());
    h[32..40].copy_from_slice(b"\x02\0\x10\0data");
    h[40..].copy_from_slice(&bytes.to_le_bytes());
    h
}

#[unsafe(no_mangle)]
pub extern "C" fn jaro_paste_size(bytes: i64) -> usize {
    if bytes <= 44 || bytes % 2 != 0 || bytes > 3 * MAX as i64 {
        return 0;
    }
    let size = HEADER + (bytes as usize - HEADER).div_ceil(6) * 2;
    if size <= MAX { size } else { 0 }
}

fn convert(mut reader: impl Read, out: &mut [u8]) -> Option<()> {
    let mut h = [0; HEADER];
    reader.read_exact(&mut h).ok()?;
    let bytes = u32::from_le_bytes(h[40..].try_into().ok()?);
    if out.len() <= HEADER
        || jaro_paste_size(44 + i64::from(bytes)) != out.len()
        || h != header(48_000, bytes)
    {
        return None;
    }
    let mut pcm = vec![0i16; bytes as usize / 2 + 2 * RADIUS];
    // macOS arm64 and the recorder both use little-endian PCM. Every i16 bit pattern is valid.
    let data = unsafe {
        std::slice::from_raw_parts_mut(pcm[RADIUS..].as_mut_ptr().cast::<u8>(), bytes as usize)
    };
    reader.read_exact(data).ok()?;
    if reader.read(&mut [0]).ok()? != 0 {
        return None;
    }
    // A symmetric windowed sinc rejects frequencies above the new Nyquist
    // limit before decimation. Compute just the retained output samples.
    let mut taps = [0.; 2 * RADIUS + 1];
    for (i, tap) in taps.iter_mut().enumerate() {
        let x = (i as f64 - RADIUS as f64) * std::f64::consts::PI;
        let gain = 6700. / 24000.;
        let sinc = if x == 0. { gain } else { (x * gain).sin() / x };
        *tap = sinc * (0.5 + 0.5 * (x / RADIUS as f64).cos());
    }
    let normalization = 32768. / taps.iter().sum::<f64>();
    let coeff = taps.map(|n| (n * normalization).round() as i32);
    let bytes = (out.len() - HEADER) as u32;
    out[..HEADER].copy_from_slice(&header(16_000, bytes));
    for (frame, dst) in pcm
        .windows(coeff.len())
        .step_by(3)
        .zip(out[HEADER..].chunks_exact_mut(2))
    {
        let sum: i64 = frame
            .iter()
            .zip(coeff.iter())
            .map(|(&v, &k)| i64::from(v) * i64::from(k))
            .sum();
        let sample = ((sum + 16384) >> 15).clamp(-32768, 32767) as i16;
        dst.copy_from_slice(&sample.to_le_bytes());
    }
    Some(())
}

/// # Safety
/// Takes ownership of the readable file descriptor. The caller supplies
/// length writable bytes and keeps them alive for the duration of the call.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn jaro_paste_audio(fd: i32, target: *mut u8, length: usize) -> bool {
    if fd < 0 {
        return false;
    }
    let file = unsafe { File::from_raw_fd(fd) };
    if target.is_null() || !(HEADER + 2..=MAX).contains(&length) {
        return false;
    }
    convert(file, unsafe {
        std::slice::from_raw_parts_mut(target, length)
    })
    .is_some()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn size_and_format_are_bounded() {
        assert_eq!(jaro_paste_size(44), 0);
        assert_eq!(jaro_paste_size(i64::MAX), 0);
        assert_eq!(jaro_paste_size(44 + 3 * (MAX as i64 - 44)), MAX);
        assert_eq!(jaro_paste_size(46 + 3 * (MAX as i64 - 44)), 0);
        for length in [1, 2, 3, 4, 33] {
            let mut src = header(48_000, length * 2).to_vec();
            src.resize(44 + length as usize * 2, 0);
            let mut out = vec![0; jaro_paste_size(src.len() as i64)];
            assert!(convert(src.as_slice(), &mut out).is_some());
            src[20] = 3;
            assert!(convert(src.as_slice(), &mut out).is_none());
        }
    }
    #[test]
    fn speech_passes_and_ultrasonic_energy_does_not_alias() {
        for hz in [440., 12000.] {
            let mut src = header(48_000, 96_000).to_vec();
            for i in 0..48_000 {
                src.extend(
                    ((20000. * (i as f64 * hz * std::f64::consts::TAU / 48000.).sin()) as i16)
                        .to_le_bytes(),
                );
            }
            let mut out = vec![0; 32044];
            convert(src.as_slice(), &mut out).unwrap();
            assert_eq!(&out[..44], &header(16000, 32000));
            let peak = out[144..31944]
                .chunks_exact(2)
                .map(|s| i16::from_le_bytes([s[0], s[1]]).unsigned_abs())
                .max()
                .unwrap();
            if hz < 1000. {
                assert!(peak > 19000);
            } else {
                assert!(peak < 100);
            }
        }
    }
}
