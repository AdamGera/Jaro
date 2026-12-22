//! Stage only the requested regular audio file under a unique private name.
use crate::{
    error::CliError,
    store::{SessionStore, get_meeting},
};
use std::{
    fs::{self, OpenOptions},
    io::{self, Read},
    path::{Path, PathBuf},
};
use uuid::Uuid;

pub(crate) struct Staged(PathBuf);
impl Drop for Staged {
    fn drop(&mut self) {
        if !self.0.as_os_str().is_empty() {
            let _ = fs::remove_file(&self.0);
        }
    }
}

pub(crate) fn stage(source: &Path, root: &Path, id: Uuid) -> Result<Staged, CliError> {
    let input = crate::store::open_record(source)?;
    let meta = input.metadata()?;
    if !meta.is_file() || meta.len() == 0 {
        return Err(CliError::value("Choose a non-empty audio file."));
    }
    let path = root.join(format!(".meeting-import-{id}"));
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut dest = options.open(&path)?;
    let staged = Staged(path);
    // Limit reads even if a recorder is still appending to the file.
    let copied = io::copy(&mut input.take(meta.len()), &mut dest);
    drop(dest);
    if copied? != meta.len() {
        return Err(CliError::runtime(
            "The audio changed during import. Try again.",
        ));
    }
    Ok(staged)
}

pub(crate) fn source(
    store: &SessionStore,
    target: &str,
    retry: bool,
) -> Result<(PathBuf, String), CliError> {
    let (path, name) = if retry {
        let row = get_meeting(store, target, false, None, false, true)?;
        if !matches!(
            row["status"].as_str(),
            Some("complete" | "failed" | "error")
        ) || row["finalizationPending"] == true
        {
            return Err(CliError::value(
                "Wait for the meeting to finish before re-transcribing.",
            ));
        }
        let id = row["id"]
            .as_str()
            .ok_or_else(|| CliError::missing(target))?;
        let path = store
            .media_path(id)
            .map_err(|_| CliError::value("This meeting has no saved audio."))?;
        let title = row["name"]
            .as_str()
            .unwrap_or("Meeting")
            .replace(['/', '\\'], "-");
        let ext = path.extension().and_then(|s| s.to_str()).unwrap_or("audio");
        let title: String = title.chars().take(200).collect();
        (path.clone(), format!("{title} (new transcript).{ext}"))
    } else {
        let path = PathBuf::from(target);
        let name = path
            .file_name()
            .and_then(|s| s.to_str())
            .ok_or_else(|| CliError::value("Choose an audio file."))?;
        (path.clone(), name.to_owned())
    };
    Ok((path, name))
}

impl Staged {
    // The portable front end owns cleanup through the owner RPC.
    #[cfg(feature = "portable-library")]
    pub(crate) fn hand_off(mut self) {
        self.0.clear();
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::os::unix::fs::{PermissionsExt, symlink};
    #[test]
    fn staging_is_private_and_does_not_follow_links() {
        let dir = std::env::temp_dir().join(Uuid::new_v4().to_string());
        fs::create_dir(&dir).unwrap();
        let file = dir.join("input.wav");
        fs::write(&file, b"recording").unwrap();
        let id = Uuid::new_v4();
        let staged = stage(&file, &dir, id).unwrap();
        let dest = staged.0.clone();
        assert_eq!(fs::read(&dest).unwrap(), b"recording");
        assert_eq!(fs::metadata(&dest).unwrap().permissions().mode() & 0o077, 0);
        assert!(stage(&file, &dir, id).is_err());
        drop(staged);
        assert!(!dest.exists());
        symlink(&file, dir.join("link")).unwrap();
        assert!(stage(&dir.join("link"), &dir, id).is_err());
        assert_eq!(fs::read(&file).unwrap(), b"recording");
        fs::remove_dir_all(&dir).unwrap();
    }
}
