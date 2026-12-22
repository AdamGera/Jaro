//! Opaque redactions and inside borders on a tightly packed RGBA bitmap.
/// # Safety
/// The caller owns an exclusive, writable width * height * 4 byte buffer.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn jaro_mark_rect(
    rgba: *mut u8,
    width: usize,
    height: usize,
    x: usize,
    y: usize,
    w: usize,
    h: usize,
    highlight: bool,
) -> bool {
    if rgba.is_null()
        || width > 1600
        || height > 1600
        || w == 0
        || h == 0
        || x.saturating_add(w) > width
        || y.saturating_add(h) > height
    {
        return false;
    }
    let pixels = unsafe { std::slice::from_raw_parts_mut(rgba, width * height * 4) };
    let color = if highlight {
        [255, 210, 0, 255]
    } else {
        [0, 0, 0, 255]
    };
    let border = 4.min(w.div_ceil(2));
    for row in 0..h {
        let start = ((row + y) * width + x) * 4;
        let line = &mut pixels[start..start + w * 4];
        if highlight && row >= 4 && row + 4 < h && w > 8 {
            for side in [0, w - border] {
                for pixel in line[side * 4..(side + border) * 4].chunks_exact_mut(4) {
                    pixel.copy_from_slice(&color);
                }
            }
        } else {
            for pixel in line.chunks_exact_mut(4) {
                pixel.copy_from_slice(&color);
            }
        }
    }
    true
}

#[test]
fn marks_stay_inside_the_drag_and_redaction_is_opaque() {
    let mut image = [11u8; 16 * 16 * 4];
    let pos = |x: usize, y: usize| (y * 16 + x) * 4;
    unsafe {
        assert!(!jaro_mark_rect(
            image.as_mut_ptr(),
            16,
            16,
            usize::MAX,
            0,
            10,
            10,
            false
        ));
        assert!(jaro_mark_rect(
            image.as_mut_ptr(),
            16,
            16,
            1,
            2,
            13,
            12,
            true
        ));
        assert_eq!(image[pos(0, 2)], 11);
        assert_eq!(image[pos(1, 2)], 255);
        assert_eq!(image[pos(6, 8)], 11);
        assert_eq!(image[pos(14, 6)], 11);
        assert!(jaro_mark_rect(
            image.as_mut_ptr(),
            16,
            16,
            6,
            8,
            1,
            1,
            false
        ));
        assert_eq!(&image[pos(6, 8)..pos(7, 8)], &[0, 0, 0, 255]);
    }
}
