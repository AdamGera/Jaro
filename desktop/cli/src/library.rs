//! Owned-library operations used by the Windows and Linux CLI front ends.
//! No connection to a live owner or access to its credentials is needed.
#![allow(dead_code)]
mod annotations;
mod error;
mod frames;
mod meeting_source;
#[cfg(unix)]
mod paths;
#[cfg(windows)]
mod paths {
    include!("casefold.rs");
    pub fn open_private_regular(path: &std::path::Path) -> std::io::Result<Option<std::fs::File>> {
        crate::store::open_record(path).map(Some)
    }
}
mod search;
mod store;
mod tags;
mod time_util;
mod zoom;

fn run() -> Result<(), error::CliError> {
    let mut args = std::env::args_os().skip(1);
    let root = args
        .next()
        .map(std::path::PathBuf::from)
        .filter(|path| path.is_absolute())
        .ok_or_else(|| error::CliError::value("Choose a library."))?;
    let store = store::SessionStore::new(root);
    let action = args.next().unwrap_or_default();
    let args = args
        .map(|s| {
            s.into_string()
                .map_err(|_| error::CliError::value("Invalid argument."))
        })
        .collect::<Result<Vec<_>, _>>()?;
    match action.to_str() {
        Some("import" | "retranscribe") if args.len() == 2 => {
            let id = uuid::Uuid::parse_str(&args[0])
                .map_err(|_| error::CliError::value("Invalid staging ID."))?;
            let (path, name) = meeting_source::source(&store, &args[1], action == "retranscribe")?;
            let staged = meeting_source::stage(&path, &store.root, id)?;
            println!("{}", serde_json::json!({"name": name}));
            staged.hand_off();
            Ok(())
        }
        Some("tags") => tags::run(&store, &args, true),
        Some("zoom") => zoom::run(&store, &args, true),
        Some("frames") => frames::run(&store, &args, true),
        _ => Err(error::CliError::value("Unknown library command.")),
    }
}

fn main() {
    if let Err(error) = run() {
        eprintln!("{error}");
        std::process::exit(1);
    }
}
