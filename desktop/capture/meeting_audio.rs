//! Sample-accurate meeting controls. Commands are timestamped on the recorder
//! clock, so late audio callbacks follow the state at capture, not at delivery.
//! The host serializes access and owns all three non-overlapping PCM buffers.
// This state is private to a single dictation. The switch is one-way to
// prevent clock jitter and differing device gains from causing flapping.
#[repr(C)]
#[derive(Default)]
pub struct BackupMic {
    last_signal: f64,
    last_packet: f64,
    started: f64,
    active: bool,
}

impl BackupMic {
    fn select(&mut self, backup: bool, time: f64, samples: &[f32]) -> bool {
        if self.active {
            return backup;
        }
        if self.started == 0.0 {
            self.started = time;
            self.last_signal = time;
            self.last_packet = time;
        }
        if !backup {
            self.last_packet = time;
            // Treat digitally muted and constant DC buffers as silent.
            if let Some(first) = samples.first()
                && samples.iter().any(|v| (*v - first).abs() > 0.00003)
            {
                self.last_signal = time;
            }
            return true;
        }
        let stalled = time - self.last_packet >= 0.12;
        let silent = time - self.last_signal >= 0.12;
        if stalled || (silent && samples.iter().any(|v| v.abs() > 0.002)) {
            self.active = true;
        }
        self.active
    }
}

/// # Safety
/// The host serializes access to a zero-initialized gate and supplies
/// count readable, aligned floating-point samples.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn jaro_select_mic(
    gate: *mut BackupMic,
    backup: bool,
    time: f64,
    data: *const f32,
    count: usize,
) -> bool {
    if gate.is_null() || data.is_null() || count == 0 || !time.is_finite() {
        return false;
    }
    unsafe { (*gate).select(backup, time, std::slice::from_raw_parts(data, count)) }
}

#[test]
fn backup_respects_primary_signal_and_sticks_after_loss() {
    let mut gate = BackupMic::default();
    let speech = &[0., 0.01];
    for i in 0..50 {
        let t = 1. + i as f64 / 100.;
        assert!(gate.select(false, t, speech));
        assert!(!gate.select(true, t, speech));
    }
    assert!(gate.select(false, 1.64, &[0.; 32]));
    assert!(!gate.select(true, 1.64, &[0.; 32]));
    assert!(gate.select(true, 1.65, speech));
    assert!(!gate.select(false, 1.66, speech));
    assert!(gate.select(true, 1.67, &[0.; 32]));
    let mut next = BackupMic::default();
    assert!(next.select(false, 1., speech));
    assert!(next.select(true, 1.15, &[0.; 32]));
}

const PAUSED: u8 = 1;
const MUTED: u8 = 2;

#[derive(Clone, Copy, Default)]
struct Change {
    frame: u64,
    saved: u64,
    flags: u8,
}

impl Change {
    fn position(self, frame: u64) -> u64 {
        self.saved
            + if self.flags & PAUSED != 0 {
                0
            } else {
                frame - self.frame
            }
    }
}

#[derive(Default)]
pub struct Timeline(Vec<Change>);

impl Timeline {
    fn at(&self, frame: u64) -> (Change, &[Change]) {
        let (past, future) = self
            .0
            .split_at(self.0.partition_point(|c| c.frame <= frame));
        (past.last().copied().unwrap_or_default(), future)
    }
    fn push(&mut self, frame: u64, flags: u8) {
        let last = self.0.last().copied().unwrap_or_default();
        if flags == last.flags {
            return;
        }
        let frame = frame.max(last.frame);
        self.0.push(Change {
            frame,
            saved: last.position(frame),
            flags,
        });
    }
    fn apply(&self, mut frame: u64, mix: &mut [i16], mic: &mut [i16], system: &mut [i16]) -> usize {
        let (mut state, mut future) = self.at(frame);
        let (mut input, mut output) = (0, 0);
        while input < mix.len() {
            let remaining = mix.len() - input;
            let n = future
                .first()
                .map_or(remaining, |c| remaining.min((c.frame - frame) as usize));
            let end = input + n;
            if state.flags & PAUSED == 0 {
                if state.flags & MUTED != 0 {
                    mic[output..output + n].fill(0);
                    for (m, s) in mix[output..output + n].iter_mut().zip(&system[input..end]) {
                        *m = *s / 2;
                    }
                } else if output != input {
                    mix.copy_within(input..end, output);
                    mic.copy_within(input..end, output);
                }
                if output != input {
                    system.copy_within(input..end, output);
                }
                output += n;
            }
            input = end;
            frame += n as u64;
            if let Some((next, tail)) = future.split_first() {
                state = *next;
                future = tail;
            }
        }
        output
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn jaro_timeline_new() -> *mut Timeline {
    Box::into_raw(Box::default())
}

/// # Safety
/// Consume exactly once the pointer returned by jaro_timeline_new.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn jaro_timeline_free(timeline: *mut Timeline) {
    drop(unsafe { Box::from_raw(timeline) })
}

#[unsafe(no_mangle)]
pub extern "C" fn jaro_control(timeline: &mut Timeline, frame: u64, flags: u8) {
    timeline.push(frame, flags)
}

#[unsafe(no_mangle)]
pub extern "C" fn jaro_saved_frame(timeline: &Timeline, frame: u64) -> u64 {
    timeline.at(frame).0.position(frame)
}

/// # Safety
/// All buffers are exclusively borrowed, valid for count i16 samples and disjoint.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn jaro_apply_audio(
    timeline: &Timeline,
    frame: u64,
    count: usize,
    mix: *mut i16,
    mic: *mut i16,
    system: *mut i16,
) -> usize {
    if count == 0 {
        return 0;
    }
    unsafe {
        timeline.apply(
            frame,
            std::slice::from_raw_parts_mut(mix, count),
            std::slice::from_raw_parts_mut(mic, count),
            std::slice::from_raw_parts_mut(system, count),
        )
    }
}

#[test]
fn interleaved_controls_keep_three_tracks_and_copy_offsets_aligned() {
    let mut t = Timeline::default();
    for (frame, flags) in [
        (2, MUTED),
        (4, PAUSED | MUTED),
        (5, PAUSED),
        (7, 0),
        (8, MUTED),
        (9, 0),
    ] {
        t.push(frame, flags);
    }
    for chunk in 1..=11 {
        let mut out = vec![];
        for start in (0..11).step_by(chunk) {
            let len = chunk.min(11 - start);
            let mut mix = vec![111; len];
            let mut mic = vec![222; len];
            let mut sys = (start..start + len)
                .map(|i| i as i16 * 2)
                .collect::<Vec<_>>();
            assert_eq!(jaro_saved_frame(&t, start as u64), out.len() as u64);
            let n = t.apply(start as u64, &mut mix, &mut mic, &mut sys);
            out.extend((0..n).map(|i| (mix[i], mic[i], sys[i])));
        }
        assert_eq!(
            out,
            [
                (111, 222, 0),
                (111, 222, 2),
                (2, 0, 4),
                (3, 0, 6),
                (111, 222, 14),
                (8, 0, 16),
                (111, 222, 18),
                (111, 222, 20)
            ]
        );
    }
}
#[test]
fn simultaneous_changes_and_entirely_paused_buffer() {
    let mut t = Timeline::default();
    t.push(0, PAUSED);
    t.push(4, 0);
    t.push(4, MUTED);
    assert_eq!(t.apply(0, &mut [1; 4], &mut [1; 4], &mut [1; 4]), 0);
    assert_eq!(jaro_saved_frame(&t, 6), 2);
    assert_eq!(t.at(4).0.flags, MUTED);
}
