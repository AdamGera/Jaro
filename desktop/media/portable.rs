//! In-process desktop helpers for the portable workspace.
mod history_diff;
mod portable_audio;
mod speakers;

/// Return the number of edits or -1 for invalid UTF-8 or insufficient capacity.
/// Each edit is a pair of half-open byte ranges, original followed by delivered.
///
/// # Safety
/// Both inputs must be valid for their byte lengths. Output must point to
/// capacity writable, aligned arrays of four usize values disjoint from inputs.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn jaro_history_diff(
    original: *const u8,
    original_len: usize,
    delivered: *const u8,
    delivered_len: usize,
    output: *mut [usize; 4],
    capacity: usize,
) -> isize {
    if original.is_null() || delivered.is_null() || output.is_null() {
        return -1;
    }
    let Ok(before) =
        std::str::from_utf8(unsafe { std::slice::from_raw_parts(original, original_len) })
    else {
        return -1;
    };
    let Ok(after) =
        std::str::from_utf8(unsafe { std::slice::from_raw_parts(delivered, delivered_len) })
    else {
        return -1;
    };
    let edits = history_diff::changes(before, after);
    if edits.len() > capacity {
        return -1;
    }
    unsafe {
        std::ptr::copy_nonoverlapping(edits.as_ptr(), output, edits.len());
    }
    edits.len() as isize
}

#[test]
fn utf8_comparison_ranges() {
    let before = "猫 one two three";
    let after = "猫 1 two 3";
    let mut output = [[0; 4]; 2];
    let mut compare = |a: &[u8], n| unsafe {
        jaro_history_diff(
            a.as_ptr(),
            a.len(),
            after.as_ptr(),
            after.len(),
            output.as_mut_ptr(),
            n,
        )
    };
    assert_eq!(compare(&[0xff], 2), -1);
    assert_eq!(compare(before.as_bytes(), 1), -1);
    assert_eq!(compare(after.as_bytes(), 2), 0);
    assert_eq!(compare(before.as_bytes(), 2), 2);
    assert_eq!(output, [[4, 7, 4, 5], [12, 17, 10, 11]]);
}

#[cfg(windows)]
fn system_scale() -> Option<f64> {
    use std::ffi::c_void;
    #[link(name = "advapi32")]
    unsafe extern "system" {
        fn RegGetValueW(
            key: isize,
            path: *const u16,
            name: *const u16,
            flags: u32,
            kind: *mut u32,
            data: *mut c_void,
            size: *mut u32,
        ) -> i32;
    }
    let path = "Software\\Microsoft\\Accessibility\0"
        .encode_utf16()
        .collect::<Vec<_>>();
    let key = "TextScaleFactor\0".encode_utf16().collect::<Vec<_>>();
    let mut value = 0u32;
    let mut size = 4u32;
    // HKEY_CURRENT_USER, RRF_RT_REG_DWORD
    let result = unsafe {
        RegGetValueW(
            -2147483647,
            path.as_ptr(),
            key.as_ptr(),
            0x10,
            std::ptr::null_mut(),
            (&raw mut value).cast(),
            &mut size,
        )
    };
    (result == 0 && size == 4).then_some(value as f64 / 100.)
}

#[cfg(target_os = "linux")]
fn system_scale() -> Option<f64> {
    use std::ffi::{c_char, c_void};
    #[link(name = "gio-2.0")]
    unsafe extern "C" {
        fn g_settings_schema_source_get_default() -> *mut c_void;
        fn g_settings_schema_source_lookup(
            source: *mut c_void,
            name: *const c_char,
            recursive: i32,
        ) -> *mut c_void;
        fn g_settings_schema_has_key(schema: *mut c_void, key: *const c_char) -> i32;
        fn g_settings_schema_unref(schema: *mut c_void);
        fn g_settings_new_full(
            schema: *mut c_void,
            backend: *mut c_void,
            path: *const c_char,
        ) -> *mut c_void;
        fn g_settings_get_double(settings: *mut c_void, key: *const c_char) -> f64;
    }
    #[link(name = "gobject-2.0")]
    unsafe extern "C" {
        fn g_object_unref(object: *mut c_void);
    }
    // GTK is already required by the host. The GNOME schema is optional.
    unsafe {
        let source = g_settings_schema_source_get_default();
        if source.is_null() {
            return None;
        }
        let schema =
            g_settings_schema_source_lookup(source, c"org.gnome.desktop.interface".as_ptr(), 1);
        if schema.is_null() {
            return None;
        }
        let key = c"text-scaling-factor".as_ptr();
        let scale = (g_settings_schema_has_key(schema, key) != 0).then(|| {
            let settings = g_settings_new_full(schema, std::ptr::null_mut(), std::ptr::null());
            let value = g_settings_get_double(settings, key);
            g_object_unref(settings);
            value
        });
        g_settings_schema_unref(schema);
        scale
    }
}

#[cfg(not(any(target_os = "linux", windows)))]
fn system_scale() -> Option<f64> {
    None
}

#[unsafe(no_mangle)]
pub extern "C" fn jaro_text_scale_percent() -> u32 {
    (system_scale()
        .filter(|n| n.is_finite() && *n > 0.)
        .unwrap_or(1.)
        .clamp(0.8, 2.25)
        * 100.)
        .round() as u32
}
