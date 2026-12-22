//! Decode one range in a single FFmpeg pass. Keep one RGB frame in memory
//! and apply backpressure to the decoder while writing PNGs.
use crate::{
    annotations::annotation_detail,
    error::CliError,
    store::SessionStore,
    time_util::parse_offset,
    zoom::{INPUT, duration, output_parent, tool, write_png},
};
use serde_json::{Value, json};
use std::{
    fs,
    io::{BufRead, BufReader, Read},
    path::{Path, PathBuf},
    process::Stdio,
    thread,
    time::{Duration, Instant},
};
use uuid::Uuid;

const USAGE: &str =
    "jardctl annotate frames [ID] --from TIME --to TIME [--fps 1..240] [--output DIR]";
const MAX_PIXELS: usize = 8192 * 4320;

fn write_frames(input: impl Read, folder: &Path, count: usize) -> Result<Vec<PathBuf>, CliError> {
    let mut input = BufReader::new(input);
    let mut paths = Vec::new();
    let invalid = || CliError::value("The decoder returned an invalid or oversized video frame.");
    let mut pixels = Vec::new();
    let mut header = String::new();
    for i in 1..=count {
        header.clear();
        if input.by_ref().take(4).read_line(&mut header)? == 0 {
            break;
        }
        if header != "P6\n" {
            return Err(invalid());
        }
        header.clear();
        input.by_ref().take(32).read_line(&mut header)?;
        let mut parts = header.split_ascii_whitespace();
        let mut dim = || parts.next()?.parse::<u32>().ok().filter(|&d| d > 0);
        let w = dim().ok_or_else(invalid)?;
        let h = dim().ok_or_else(invalid)?;
        let size = (w as usize)
            .checked_mul(h as usize)
            .filter(|&n| n <= MAX_PIXELS)
            .ok_or_else(invalid)?;
        if parts.next().is_some() || !header.ends_with('\n') {
            return Err(invalid());
        }
        header.clear();
        input.by_ref().take(5).read_line(&mut header)?;
        if header != "255\n" {
            return Err(invalid());
        }
        pixels.resize(size * 3, 0);
        input.read_exact(&mut pixels)?;
        let path = folder.join(format!("frame-{i:03}.png"));
        write_png(&path, w as usize, h as usize, &pixels)?;
        paths.push(path);
    }
    Ok(paths)
}

fn export(
    movie: &Path,
    folder: &Path,
    start: f64,
    fps: u32,
    count: usize,
    deadline: Instant,
) -> Result<Vec<PathBuf>, CliError> {
    // Keep frames preceding the seek available to the fps filter. Rounding
    // presentation times up prevents an event from appearing one frame early.
    let mut child = tool("ffmpeg")
        .args([
            "-hide_banner",
            "-v",
            "error",
            "-nostdin",
            "-noaccurate_seek",
            "-ss",
            &format!("{start:.6}"),
            "-threads",
            "2",
            "-filter_threads",
            "1",
        ])
        .args(INPUT)
        .arg("-i")
        .arg(movie)
        .args([
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-vf",
            &format!("fps={fps}:start_time=0:round=up"),
            "-frames:v",
            &count.to_string(),
            "-c:v",
            "ppm",
            "-threads",
            "1",
            "-f",
            "image2pipe",
            "pipe:1",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()?;
    let stdout = child.stdout.take().unwrap();
    thread::scope(|scope| {
        let worker = scope.spawn(move || write_frames(stdout, folder, count));
        let status = loop {
            match child.try_wait() {
                Ok(Some(status)) => break status,
                Ok(None) if Instant::now() < deadline => thread::sleep(Duration::from_millis(5)),
                other => {
                    let _ = child.kill();
                    let _ = child.wait();
                    other?;
                    return Err(CliError::runtime(
                        "Frame export timed out. Try a shorter range.",
                    ));
                }
            }
        };
        let paths = worker
            .join()
            .map_err(|_| CliError::runtime("Frame writer stopped."))??;
        if !status.success() {
            return Err(CliError::value("Could not decode annotation frames."));
        }
        Ok(paths)
    })
}

fn saved(detail: &Value, start: f64, end: f64, fps: u32) -> Result<Value, CliError> {
    let margin = 0.5 / f64::from(fps);
    let mut paths = Vec::new();
    let mut times = Vec::new();
    for item in detail["keyframes"].as_array().into_iter().flatten() {
        if let (Some(t), Some(path)) = (item["time"].as_f64(), item["path"].as_str())
            && (start - margin..=end + margin).contains(&t)
            && Path::new(path).is_file()
        {
            paths.push(path);
            times.push(t);
        }
    }
    if paths.is_empty() {
        return Err(CliError::value(if detail["keyframes"].is_array() {
            "The requested range contains no saved stills."
        } else if detail["videoPath"].is_string() {
            "The requested range contains no video frames."
        } else {
            "This annotation has no video available."
        }));
    }
    Ok(
        json!({"id":detail["id"],"from":start,"to":end,"fps":fps,"source":"saved","frames":paths,"frameTimes":times}),
    )
}

pub fn run(store: &SessionStore, args: &[String], json_out: bool) -> Result<(), CliError> {
    let usage = || CliError::usage(USAGE);
    let (mut id, mut from, mut to, mut fps, mut output) = (None, None, None, 4u32, None);
    let mut args = args.iter().map(String::as_str);
    while let Some(key) = args.next() {
        let (key, value) = key
            .split_once('=')
            .map_or((key, None), |(k, v)| (k, Some(v)));
        let mut take = || value.or_else(|| args.next()).ok_or_else(usage);
        match key {
            "--json" if value.is_none() => {}
            "--from" => from = Some(take()?),
            "--to" => to = Some(take()?),
            "--fps" => fps = take()?.parse().map_err(|_| usage())?,
            "--output" => output = Some(PathBuf::from(take()?)),
            arg if !arg.starts_with('-') && id.is_none() => id = Some(arg),
            _ => return Err(usage()),
        }
    }
    let start = parse_offset(from)?.ok_or_else(usage)? as f64 / 1000.;
    let end = parse_offset(to)?.ok_or_else(usage)? as f64 / 1000.;
    if start > end || !(1..=240).contains(&fps) {
        return Err(usage());
    }
    let detail = annotation_detail(store, id.unwrap_or("latest"), false)?;
    let result = if let Some(path) = detail["videoPath"].as_str() {
        let movie = Path::new(path).canonicalize()?;
        let parent = output_parent(store, &movie, output)?;
        let deadline = Instant::now() + Duration::from_secs(45);
        let duration = duration(&movie, deadline)?;
        if start >= duration {
            return Err(CliError::value(
                "The frame range starts at or beyond the end of the video.",
            ));
        }
        let end = end.min(duration);
        let count = (((end - start) * f64::from(fps) - 1e-9).ceil() as usize).max(1);
        if count > 240 {
            return Err(CliError::value("One export writes up to 240 frames."));
        }
        let folder = parent.join(format!("jaro-annotation-{}", Uuid::new_v4()));
        crate::zoom::create_output(&folder)?;
        match export(&movie, &folder, start, fps, count, deadline) {
            Ok(paths) if !paths.is_empty() => {
                json!({"id":detail["id"],"from":start,"to":end,"fps":fps,"frames":paths})
            }
            other => {
                let _ = fs::remove_dir_all(&folder);
                other?;
                saved(&detail, start, end, fps)?
            }
        }
    } else {
        saved(&detail, start, end, fps)?
    };
    if json_out {
        println!("{result}");
    } else {
        for path in result["frames"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(Value::as_str)
        {
            println!("{path}");
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rejects_bad_ppm_before_writing() {
        for bytes in [
            "P6\n1 1\n255\na",
            "P6\n9999999 9999999\n255\n",
            "P6\n0 3\n255\n",
            "P5\n1 1\n255\nx",
        ] {
            assert!(write_frames(bytes.as_bytes(), Path::new("."), 1).is_err());
        }
    }
}
