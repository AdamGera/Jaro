use std::sync::LazyLock;

use regex::Regex;
use serde_json::{Value, json};

use crate::error::CliError;
use crate::paths::casefold;
use crate::time_util::timestamp;

static PASSAGE_CITATION: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[ \t]*\[P\d+(?:\s*[,;]\s*P?\d+)*\]").unwrap());

pub fn chapter_list(session: &Value) -> Value {
    let version = &session["overview"]["version"];
    let mut chapters = Vec::<Value>::new();
    if let Some(topics) = version["topics"].as_array() {
        for (index, topic) in topics.iter().enumerate() {
            let Some(start) = topic["start"].as_f64().filter(|start| *start >= 0.0) else {
                continue;
            };
            let label = PASSAGE_CITATION.replace_all(topic["label"].as_str().unwrap_or(""), "");
            let detail = PASSAGE_CITATION.replace_all(topic["detail"].as_str().unwrap_or(""), "");
            if let Some(previous) = chapters.last_mut() {
                previous["end"] = json!(start);
            }
            chapters.push(json!({
                "number": index + 1, "start": start, "end": null,
                "label": label.trim(), "detail": detail.trim()
            }));
        }
    }
    json!({"id": session["id"], "title": session["name"], "language": version["language"], "chapters": chapters})
}

pub fn chapter_detail(
    session: &Value,
    number: u64,
    speaker: Option<&str>,
) -> Result<Value, CliError> {
    let listing = chapter_list(session);
    let topic = listing["chapters"]
        .as_array()
        .and_then(|chapters| {
            chapters
                .iter()
                .find(|chapter| chapter["number"].as_u64() == Some(number))
        })
        .ok_or_else(|| CliError::value(format!("This recording has no saved chapter {number}.")))?;
    let start = topic["start"].as_f64().unwrap();
    let end = topic["end"].as_f64();
    let transcript = &session["transcript"];
    let fallback = [json!({"text": transcript["text"], "start": 0})];
    let segments = transcript["segments"]
        .as_array()
        .filter(|segments| !segments.is_empty())
        .map_or(fallback.as_slice(), Vec::as_slice);
    let mut words = transcript["words"]
        .as_array()
        .into_iter()
        .flatten()
        .peekable();
    let speaker_filter = speaker.filter(|name| !name.is_empty()).map(casefold);
    let mut turns = Vec::new();
    for segment in segments {
        let original = segment["text"].as_str().unwrap_or("");
        let channel = segment["speaker"].as_i64().filter(|channel| *channel != 0);
        let mut at = segment["start"].as_f64().unwrap_or(0.0);
        let mut stop = segment["end"].as_f64();
        let mut first = (at >= start).then_some(0);
        let mut last = None;
        let mut offset = 0;
        while offset < original.len() {
            let Some(&word) = words.peek() else { break };
            if let (Some(channel), Some(word_channel)) = (channel, word["speaker"].as_i64()) {
                if word_channel != 0 && channel != word_channel {
                    break;
                }
            }
            let text = word["text"].as_str().unwrap_or("");
            if text.is_empty() {
                words.next();
                continue;
            }
            let Some(found) = original[offset..].find(text) else {
                break;
            };
            let position = found + offset;
            offset = position + text.len();
            words.next();
            let Some(time) = word["start"].as_f64() else {
                continue;
            };
            if first.is_none() && time >= start {
                first = Some(position);
                at = time;
            }
            if last.is_none() && end.is_some_and(|limit| time >= limit) {
                last = Some(position);
                stop = Some(time);
            }
        }
        let Some(first) = first else { continue };
        if end.is_some_and(|limit| at >= limit) {
            continue;
        }
        let text = original
            .get(first..last.unwrap_or(original.len()))
            .unwrap_or("")
            .trim();
        let label = channel.map(|channel| {
            if let Some(name) = transcript["speakerNames"][channel.to_string()]
                .as_str()
                .map(str::trim)
                .filter(|name| !name.is_empty())
            {
                return name.to_string();
            }
            if (1..=26).contains(&channel) {
                format!("Speaker {}", char::from(b'A' + channel as u8 - 1))
            } else {
                format!("Speaker {channel}")
            }
        });
        if !text.is_empty()
            && speaker_filter.as_ref().is_none_or(|filter| {
                label
                    .as_deref()
                    .is_some_and(|name| casefold(name) == *filter)
            })
        {
            turns.push(json!({"start": at, "end": stop, "speaker": label, "text": text}));
        }
    }
    Ok(json!({
        "id": listing["id"], "title": listing["title"], "language": listing["language"], "chapter": topic, "turns": turns
    }))
}

pub fn chapter_clock(seconds: f64) -> String {
    let formatted = timestamp(seconds.floor(), false, false);
    if formatted.len() == 5 {
        formatted
            .strip_prefix('0')
            .unwrap_or(&formatted)
            .to_string()
    } else {
        formatted
    }
}

pub fn chapter_markdown(detail: &Value) -> String {
    let topic = &detail["chapter"];
    let mut lines = vec![format!("## {}", topic["label"].as_str().unwrap_or(""))];
    if let Some(description) = topic["detail"].as_str().filter(|text| !text.is_empty()) {
        lines.push(description.to_string());
    }
    if let Some(turns) = detail["turns"].as_array() {
        for turn in turns {
            let clock = chapter_clock(turn["start"].as_f64().unwrap_or(0.0));
            let text = turn["text"].as_str().unwrap_or("");
            let speaker = turn["speaker"]
                .as_str()
                .map_or_else(String::new, |name| format!(" {name}"));
            lines.push(format!("**{clock}{speaker}**  {text}"));
        }
    }
    lines.join("\n\n")
}
