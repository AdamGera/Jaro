//! Secondary dictation evidence. Only run the floor estimator after a negative
//! detector result. Work in linear power, with no FFT, logs or full sort.
use crate::pause_segmenter::{FRAME_SAMPLES, SAMPLE_RATE};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Evidence {
    Detected,
    Unconfirmed,
    Silent,
}

impl Evidence {
    pub fn accepts(self, text: &str) -> bool {
        if self == Self::Silent || text.trim().is_empty() {
            return false;
        }
        if self == Self::Detected {
            return true;
        }
        // Do not convert the stock captions produced over noise into a paste.
        let normalized: String = text
            .chars()
            .filter(|c| c.is_alphanumeric())
            .take(20) // All rejected captions are shorter than 20 letters.
            .map(|c| c.to_ascii_lowercase())
            .collect();
        !matches!(
            normalized.as_str(),
            "" | "thankyou"
                | "thankyouverymuch"
                | "thankyousomuch"
                | "thankyouforwatching"
                | "thanksforwatching"
                | "thanks"
                | "okay"
                | "ok"
                | "bye"
                | "byebye"
                | "you"
        )
    }
}

pub fn over_noise(samples: &[f32], minimum_ms: usize) -> bool {
    const FRAMES: usize = 5; // 100 ms
    const FLOOR: f64 = 0.0000316227766; // -45 dBFS
    if samples.len() < SAMPLE_RATE * minimum_ms / 1000 {
        return false;
    }
    let mut powers = Vec::with_capacity(samples.len() / FRAME_SAMPLES);
    for frame in samples.chunks_exact(FRAME_SAMPLES) {
        let (mut sum, mut sq) = (0., 0.);
        for &sample in frame {
            let v = f64::from(sample);
            sum += v;
            sq += v * v;
        }
        let mean = sum / FRAME_SAMPLES as f64;
        let power = sq / FRAME_SAMPLES as f64 - mean * mean;
        if !power.is_finite() {
            return false;
        }
        powers.push(power);
    }
    let mut windows: Vec<f64> = powers
        .chunks_exact(FRAMES)
        .map(|w| w.iter().sum::<f64>() / FRAMES as f64)
        .collect();
    if windows.len() < 4 {
        return false;
    }
    let index = (windows.len() - 1) / 10;
    let floor = *windows.select_nth_unstable_by(index, f64::total_cmp).1;
    if floor < FLOOR {
        return false;
    }
    let threshold = floor * 2.511886432; // 4 dB over the quietest tenth
    let mut total = 0;
    let mut consecutive = 0;
    for window in powers.chunks_exact(FRAMES) {
        if window.iter().filter(|p| **p >= threshold).count() < 4 {
            consecutive = 0;
            continue;
        }
        consecutive += 1;
        // Count a run only after 300 ms, excluding isolated knocks or clicks.
        if consecutive >= 3 {
            total += if consecutive == 3 { 300 } else { 100 };
            if total >= minimum_ms {
                return true;
            }
        }
    }
    false
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn steady_noise_needs_a_sustained_rise() {
        let tone: Vec<f32> = (0..SAMPLE_RATE * 3)
            .map(|i| 0.02 * (i as f32 * 0.12).sin())
            .collect();
        assert!(!over_noise(&tone, 300));
        let mut clip = tone.clone();
        for window in clip.chunks_mut(SAMPLE_RATE / 10) {
            for x in &mut window[..FRAME_SAMPLES] {
                *x *= 8.;
            }
        }
        assert!(!over_noise(&clip, 300));
        clip.clone_from(&tone);
        for x in &mut clip[SAMPLE_RATE..SAMPLE_RATE * 2] {
            *x *= 2.;
        }
        assert!(over_noise(&clip, 1000));
        assert!(over_noise(&clip[..SAMPLE_RATE * 3 / 2], 300));
        assert!(!over_noise(&clip[..SAMPLE_RATE * 3 / 2], 1000));
        clip[..SAMPLE_RATE].fill(0.);
        assert!(!over_noise(&clip, 300));
    }

    #[test]
    fn empty_pause_and_noise_captions_never_advance_the_cursor() {
        assert!(!Evidence::Detected.accepts("  \n"));
        assert!(Evidence::Detected.accepts("Thank you!"));
        assert!(!Evidence::Unconfirmed.accepts("Thank you!"));
        assert!(Evidence::Unconfirmed.accepts("Okay, let's go."));
        assert!(!Evidence::Silent.accepts("any text"));
    }
}
