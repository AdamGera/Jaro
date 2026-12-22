//! Compact History comparisons. Strip equal runs first, then align individual
//! words with bounded memory. For very large edits show one replacement.

fn tokens(text: &str) -> Vec<&str> {
    let mut result = Vec::new();
    let mut start = 0;
    let mut last = None;
    for (i, ch) in text.char_indices() {
        let whitespace = ch.is_whitespace();
        if last.is_some_and(|prev| prev != whitespace) {
            result.push(&text[start..i]);
            start = i;
        }
        last = Some(whitespace);
    }
    if start < text.len() {
        result.push(&text[start..]);
    }
    result
}

/// Byte ranges [original start, original end, delivered start, delivered end].
pub fn changes(original: &str, delivered: &str) -> Vec<[usize; 4]> {
    if original == delivered {
        return Vec::new();
    }
    let before = tokens(original);
    let after = tokens(delivered);
    let left = before
        .iter()
        .zip(&after)
        .take_while(|(a, b)| a == b)
        .count();
    let right = before[left..]
        .iter()
        .rev()
        .zip(after[left..].iter().rev())
        .take_while(|(a, b)| a == b)
        .count();
    let a = &before[left..before.len() - right];
    let b = &after[left..after.len() - right];
    let mut edits = Vec::new();
    let mut offset = before[..left].iter().map(|s| s.len()).sum::<usize>();
    let mut delivered_offset = offset;
    let stride = b.len() + 1;
    if a.is_empty() || b.is_empty() || (a.len() + 1).saturating_mul(stride) > 65_536 {
        let suffix = before[before.len() - right..]
            .iter()
            .map(|s| s.len())
            .sum::<usize>();
        return vec![[
            offset,
            original.len() - suffix,
            offset,
            delivered.len() - suffix,
        ]];
    }
    let mut lengths = vec![0u16; (a.len() + 1) * stride];
    for i in (0..a.len()).rev() {
        for j in (0..b.len()).rev() {
            let k = i * stride + j;
            lengths[k] = if a[i] == b[j] {
                1 + lengths[k + stride + 1]
            } else {
                lengths[k + stride].max(lengths[k + 1])
            };
        }
    }
    let (mut i, mut j) = (0, 0);
    while i < a.len() || j < b.len() {
        if i < a.len() && j < b.len() && a[i] == b[j] {
            offset += a[i].len();
            delivered_offset += b[j].len();
            i += 1;
            j += 1;
            continue;
        }
        let (start, inserted) = (offset, delivered_offset);
        while i < a.len() || j < b.len() {
            if i < a.len() && j < b.len() && a[i] == b[j] {
                break;
            }
            let k = i * stride + j;
            if j == b.len() || (i < a.len() && lengths[k + stride] >= lengths[k + 1]) {
                offset += a[i].len();
                i += 1;
            } else {
                delivered_offset += b[j].len();
                j += 1;
            }
        }
        edits.push([start, offset, inserted, delivered_offset]);
    }
    edits
}
