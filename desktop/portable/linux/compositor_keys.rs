//! xx-hotkey-v1. Only explicitly requested, modified single keys are eligible.
//! Each process owns a single connection. Closing its input releases all bindings.
use std::ffi::{CStr, c_char};
use std::io::{self, Write};

#[repr(C)]
struct Key {
    index: u32,
    answered: bool,
    active: bool,
    held: bool,
}

unsafe extern "C" {
    fn jaro_connect() -> bool;
    fn jaro_bind(key: *mut Key, sym: u32, mods: u32, description: *const c_char) -> bool;
    fn jaro_dispatch() -> bool;
}

fn trigger(chord: &str) -> Option<(u32, u32)> {
    let mut keys = chord.split('+');
    let key = keys.next_back()?.as_bytes();
    if key.len() != 1 || !key[0].is_ascii_alphanumeric() {
        return None;
    }
    let mut mask = 0;
    for modifier in keys {
        let bit = match modifier {
            "SHIFT" => 1,
            "CTRL" => 2,
            "ALT" => 4,
            "SUPER" => 8,
            _ => return None,
        };
        if mask & bit != 0 {
            return None;
        }
        mask |= bit;
    }
    (mask & 14 != 0).then_some((key[0].to_ascii_lowercase() as u32, mask))
}

impl Key {
    fn event(&mut self, kind: u32) -> Option<&'static str> {
        match kind {
            0 | 1 if !self.answered => {
                self.answered = true;
                self.active = kind == 0;
                Some(if self.active { "bound" } else { "denied" })
            }
            2 if self.active => {
                self.active = false;
                self.held = false;
                Some("revoked")
            }
            3 if self.active && !self.held => {
                self.held = true;
                Some("down")
            }
            4 if self.active && self.held => {
                self.held = false;
                Some("up")
            }
            _ => None,
        }
    }
}

// Called synchronously on the dispatch thread. Slots remain at fixed addresses.
#[unsafe(no_mangle)]
unsafe extern "C" fn jaro_key_event(ptr: *mut Key, kind: u32) {
    let key = unsafe { &mut *ptr };
    if let Some(message) = key.event(kind) {
        let _ = writeln!(io::stdout().lock(), "{message} {}", key.index);
    }
}

#[unsafe(no_mangle)]
unsafe extern "C" fn jaro_listen(argc: i32, argv: *const *const c_char) -> i32 {
    if argc < 3 || argc > 33 || argc % 2 == 0 {
        return 2;
    }
    let args = unsafe { std::slice::from_raw_parts(argv.add(1), argc as usize - 1) };
    if !unsafe { jaro_connect() } {
        return 3;
    }
    let mut keys: Vec<_> = (0..args.len() / 2)
        .map(|index| Key {
            index: index as u32,
            answered: false,
            active: false,
            held: false,
        })
        .collect();
    for (key, pair) in keys.iter_mut().zip(args.chunks_exact(2)) {
        let Some((sym, mods)) = unsafe { CStr::from_ptr(pair[0]) }
            .to_str()
            .ok()
            .and_then(trigger)
        else {
            return 2;
        };
        if !unsafe { jaro_bind(key, sym, mods, pair[1]) } {
            return 4;
        }
    }
    while unsafe { jaro_dispatch() } {}
    0
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn modified_keys_only() {
        assert_eq!(trigger("CTRL+ALT+SHIFT+D"), Some((100, 7)));
        assert_eq!(trigger("CTRL+SHIFT+1"), Some((49, 3)));
        for key in ["d", "SHIFT+d", "ALT+ALT+a", "CTRL+dd", "CTRL+", "META+x"] {
            assert!(trigger(key).is_none())
        }
    }
    #[test]
    fn no_repeat_or_reactivation_after_revocation() {
        let mut key = Key {
            index: 0,
            answered: false,
            active: false,
            held: false,
        };
        let events: Vec<_> = [3, 0, 3, 3, 4, 4, 3, 2, 4, 0, 3]
            .into_iter()
            .filter_map(|n| key.event(n))
            .collect();
        assert_eq!(events, ["bound", "down", "up", "down", "revoked"]);
    }
}
