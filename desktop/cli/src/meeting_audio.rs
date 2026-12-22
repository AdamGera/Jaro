//! Import through the desktop owner so recognition, speaker identification and
//! retention are exactly the same as a file selected in the Meetings workspace.
use crate::{
    control::control,
    error::CliError,
    meeting_source::{source, stage},
    paths::read_native_token,
    store::SessionStore,
};
use serde_json::json;
use uuid::Uuid;

pub const HELP: &str = "jardctl meetings import FILE [--language CODE] [--json]
jardctl meetings retranscribe ID [--language CODE] [--json]
Requires Jaro for macOS. Creates a new meeting using the configured meeting transcription provider.
The original audio, transcript, notes and tags are left unchanged. Repeat --language for multiple hints.";

pub fn run(store: &SessionStore, args: &[String], json_out: bool) -> Result<(), CliError> {
    let mut languages = Vec::new();
    let mut target = None;
    let mut iter = args[1..].iter().map(String::as_str);
    while let Some(value) = iter.next() {
        match value {
            "--json" => continue,
            "--language" => languages.push(iter.next().ok_or_else(|| CliError::usage(HELP))?),
            arg if arg.starts_with("--language=") => languages.push(&arg[11..]),
            arg if !arg.starts_with('-') && target.is_none() => target = Some(arg),
            _ => return Err(CliError::usage(HELP)),
        }
    }
    let target = target.ok_or_else(|| CliError::usage(HELP))?;
    if languages.len() > 25
        || languages.iter().any(|s| {
            s.is_empty()
                || s.len() > 12
                || !s.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
        })
    {
        return Err(CliError::value("Use a language code such as en or fr."));
    }
    let (path, name) = source(store, target, args[0] == "retranscribe")?;
    let token = read_native_token(&store.root)
        .map_err(|_| CliError::desktop_unavailable("Open Jaro before importing a meeting."))?;
    let id = Uuid::new_v4();
    let _staged = stage(&path, &store.root, id)?;
    let payload = json!({"fileId":id.to_string(),"name":name,"languages":languages});
    let result = control(
        &store.root,
        &token,
        "meeting-import",
        125,
        payload.as_object().unwrap().clone(),
    )?;
    let accepted = result["id"]
        .as_str()
        .ok_or_else(|| CliError::runtime("The desktop did not return a meeting ID."))?;
    if json_out {
        println!("{result}");
    } else {
        println!("Meeting queued: {accepted}");
    }
    Ok(())
}
