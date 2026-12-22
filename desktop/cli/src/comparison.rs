use serde_json::{Value, json};

#[path = "../../media/history_diff.rs"]
mod history_diff;

pub fn changes(original: &str, delivered: &str) -> Value {
    Value::Array(history_diff::changes(original, delivered).into_iter()
        .map(|[a,b,c,d]| json!({"byteOffset":a, "removed": &original[a..b], "inserted": &delivered[c..d]}))
        .collect())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn comparisons_roundtrip_utf8_and_large_rewrites() {
        for (a, b) in [
            ("", "new"),
            ("old", ""),
            ("same", "same"),
            ("euh 猫 a à a", "猫 A à b"),
            ("hello 👩‍🔬 again", "hello 👨‍🔬 again!"),
            (&"a ".repeat(3000), &"b ".repeat(3000)),
        ] {
            let mut result = a.to_string();
            for edit in changes(a, b).as_array().unwrap().iter().rev() {
                let i = edit["byteOffset"].as_u64().unwrap() as usize;
                let removed = edit["removed"].as_str().unwrap();
                assert!(result[i..].starts_with(removed));
                result.replace_range(i..i + removed.len(), edit["inserted"].as_str().unwrap());
            }
            assert_eq!(result, b);
        }
    }
}
