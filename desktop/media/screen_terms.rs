//! Reduce ephemeral Vision output to a small spelling vocabulary. No text
//! from the window is persisted or interpreted as a prompt/instruction.
fn terms(text: &str) -> String {
    let mut scored = Vec::new();
    for raw in text.split_whitespace().take(2048) {
        let word = raw.trim_matches(|c: char| ",.!?:;(){}[]\"“”".contains(c));
        if word.len() > 48 || word.chars().count() < 3 || !word.chars().all(char::is_alphabetic) {
            continue;
        }
        let upper = word.chars().filter(|c| c.is_uppercase()).count();
        if upper == 0 || (upper == word.chars().count() && upper > 8) {
            continue;
        }
        // Internal capitals are characteristic of names and technical terms.
        let score = if word.chars().skip(1).any(char::is_uppercase) {
            2
        } else {
            1
        };
        scored.push((score, word));
    }
    scored.sort_by_key(|(score, _)| std::cmp::Reverse(*score));
    let mut chosen: Vec<&str> = Vec::with_capacity(16);
    for (_, word) in scored {
        if !chosen.iter().any(|w| w.eq_ignore_ascii_case(word)) {
            chosen.push(word);
            if chosen.len() == 16 {
                break;
            }
        }
    }
    chosen.join("\n")
}

/// # Safety
/// Source and destination must be separate valid byte buffers of the given lengths.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn jaro_screen_terms(
    input: *const u8,
    len: usize,
    out: *mut u8,
    cap: usize,
) -> usize {
    if input.is_null() || out.is_null() || len > 65536 {
        return 0;
    }
    let Ok(text) = std::str::from_utf8(unsafe { std::slice::from_raw_parts(input, len) }) else {
        return 0;
    };
    let selected = terms(text);
    if selected.len() > cap {
        return 0;
    }
    unsafe {
        std::ptr::copy_nonoverlapping(selected.as_ptr(), out, selected.len());
    }
    selected.len()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn screen_vocabulary_preserves_names_without_lines_or_addresses() {
        assert_eq!(
            terms(
                "Élodie met Jaro on GitHub. GitHub\nfoo@Jaro.net URL: https://host/key Jaro ACME123 HEADERWITHOUTSPACES"
            ),
            "GitHub\nURL\nÉlodie\nJaro"
        );
        assert_eq!(terms("all lowercase 555-0111"), "");
        assert_eq!(terms("Jaro ".repeat(3000).as_str()), "Jaro");
    }
}
