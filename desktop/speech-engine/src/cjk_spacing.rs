//! Normalize model-inserted spaces in scripts written without word separators.

use crate::engine::Partial;

fn ideograph_or_kana(character: char) -> bool {
    matches!(
        character,
        '\u{3041}'..='\u{30ff}'
            | '\u{31f0}'..='\u{31ff}'
            | '\u{3400}'..='\u{4dbf}'
            | '\u{4e00}'..='\u{9fff}'
            | '\u{f900}'..='\u{faff}'
            | '\u{20000}'..='\u{2fa1f}'
            | '\u{30000}'..='\u{323af}'
    )
}

fn wide_punctuation(character: char) -> bool {
    matches!(
        character,
        '。' | '、'
            | '，'
            | '！'
            | '？'
            | '；'
            | '：'
            | '「'
            | '」'
            | '『'
            | '』'
            | '（'
            | '）'
            | '《'
            | '》'
    )
}

fn horizontal_space(character: char) -> bool {
    matches!(character, ' ' | '\t' | '\u{3000}')
}

pub(crate) fn tidy(text: &str) -> String {
    let mut result = String::with_capacity(text.len());
    let mut characters = text.char_indices().peekable();
    while let Some((start, character)) = characters.next() {
        if !horizontal_space(character) {
            result.push(character);
            continue;
        }
        while characters
            .peek()
            .is_some_and(|&(_, next)| horizontal_space(next))
        {
            characters.next();
        }
        let end = characters.peek().map_or(text.len(), |&(index, _)| index);
        let drop = result
            .chars()
            .next_back()
            .zip(characters.peek())
            .is_some_and(|(left, &(_, right))| {
                (ideograph_or_kana(left) && ideograph_or_kana(right))
                    || (wide_punctuation(left) && ideograph_or_kana(right))
                    || (ideograph_or_kana(left) && wide_punctuation(right))
            });
        if !drop {
            result.push_str(&text[start..end]);
        }
    }
    result
}

pub(crate) fn tidy_partial(partial: Partial) -> Partial {
    // Hold the last separator in the tentative part until the following text is known.
    let stable = tidy(partial.stable.trim_end_matches(horizontal_space));
    let whole = tidy(&(partial.stable + &partial.tentative));
    let tentative = whole[stable.len()..].to_string();
    Partial { stable, tentative }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn preserves_latin_numbers_korean_and_line_breaks() {
        assert_eq!(
            tidy("中 文 ， か な 3.5 Jaro\n한 국"),
            "中文，かな 3.5 Jaro\n한 국"
        );
        assert_eq!(tidy("use Jaro 3.5"), "use Jaro 3.5");
    }

    #[test]
    fn holds_the_chunk_separator_until_the_next_script_is_known() {
        let partial = |tentative: &str| {
            tidy_partial(Partial {
                stable: "中 文 ".into(),
                tentative: tentative.into(),
            })
        };
        assert_eq!(partial("字").stable, "中文");
        assert_eq!(partial("字").tentative, "字");
        assert_eq!(partial("Jaro").tentative, " Jaro");
    }
}
