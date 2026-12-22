//! Local text rules adapted from Christopher Langton's MIT-licensed Hex
//! dictation processor. See licenses/Christopher-Langton-MIT.txt.
//! The owner resolves profiles. This worker never opens files, runs scripts,
//! touches audio or waits for a model lease.
mod filler_words;
mod repeats;
mod spoken_formatting;
mod spoken_symbols;

use serde::Deserialize;

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Rule {
    Fillers,
    Format,
    Symbols,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    text: String,
    language: String,
    steps: Vec<Rule>,
}

impl Request {
    pub fn apply(self) -> Option<String> {
        if self.text.len() > 256 * 1024
            || self.language.len() > 32
            || !(1..=8).contains(&self.steps.len())
        {
            return None;
        }
        let language = self
            .language
            .trim()
            .split(['-', '_'])
            .next()?
            .to_ascii_lowercase();
        let lang = match language.as_str() {
            "english" => "en",
            "french" => "fr",
            "russian" => "ru",
            "italian" => "it",
            other => other,
        };
        let mut text = self.text;
        for step in self.steps {
            match step {
                Rule::Fillers => {
                    if let Some(clean) = filler_words::strip_if(&text, lang, true) {
                        text = clean;
                    }
                    if let Some(clean) = repeats::strip_if(&text, lang, true) {
                        text = clean;
                    }
                }
                Rule::Format => text = spoken_formatting::apply(&text, lang),
                Rule::Symbols => text = spoken_symbols::apply(&text, lang),
            }
        }
        Some(text)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn preserves_jaro_commands_and_language_boundaries() {
        for (lang, raw, expected) in [
            ("en-GB", "jard at sign example", "jard@example"),
            ("en", "one tab character two", "one\ttwo"),
            ("en", "x slash symbol y", "x/y"),
            ("en", "a open bracket b close bracket", "a [b]"),
            ("fr-CA", "euh de de la maison", "de la maison"),
            ("de", "um er heu", "um er heu"),
            ("ru", "раз новая строка два", "раз\nдва"),
            ("it", "uno a capo due", "uno\ndue"),
        ] {
            let req = Request {
                text: raw.into(),
                language: lang.into(),
                steps: vec![Rule::Fillers, Rule::Format, Rule::Symbols],
            };
            assert_eq!(req.apply().unwrap(), expected, "{raw}");
        }
    }
    #[test]
    fn rejects_unbounded_or_executable_steps() {
        assert!(
            serde_json::from_str::<Request>(r#"{"text":"x","language":"en","steps":["script"]}"#)
                .is_err()
        );
        let req = Request {
            text: "hello".into(),
            language: "en".into(),
            steps: vec![Rule::Format; 9],
        };
        assert!(req.apply().is_none());
    }
}
