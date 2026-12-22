//! Review a saved annotation without opening the app. Seek in the source
//! timeline and use the decoder's PTS for every returned cell.
use crate::{
    annotations::{annotation_detail, capture_document, stroke_times},
    error::CliError,
    search::words,
    store::SessionStore,
    time_util::parse_offset,
};
use regex::Regex;
use serde_json::{Value, json};
use std::{
    fs::{self, File},
    io::{BufWriter, Read, Write},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::LazyLock,
    thread,
    time::{Duration, Instant},
};
use uuid::Uuid;

const USAGE: &str = "jardctl annotate zoom [ID] (--at TIME_OR_PHRASE | --mark ID) [--span SECONDS] [--frames 1..48] [--full] [--output DIR]";
const MAX_SECONDS: f64 = 10802.;
pub(super) const INPUT: [&str; 4] = [
    "-protocol_whitelist",
    "file,pipe",
    "-format_whitelist",
    "mov",
];
const WIDTH: usize = 436;
const HEIGHT: usize = 282;

pub(super) fn create_output(folder: &Path) -> std::io::Result<()> {
    let builder = fs::DirBuilder::new();
    #[cfg(unix)]
    let mut builder = builder;
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder.create(folder)
}

pub(super) fn tool(name: &str) -> Command {
    #[cfg(windows)]
    let name = &format!("{name}.exe");
    let bundled = std::env::current_exe()
        .ok()
        .and_then(|exe| exe.parent().map(|p| p.join(name)));
    Command::new(
        bundled
            .filter(|p| p.is_file())
            .unwrap_or_else(|| PathBuf::from(name)),
    )
}

// Bound both pipes independently. A bad movie cannot fill memory with diagnostics.
fn decode(command: &mut Command, deadline: Instant) -> Result<(Vec<u8>, Vec<u8>), CliError> {
    if Instant::now() >= deadline {
        return Err(CliError::runtime("Annotation review timed out."));
    }
    let mut child = command
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()?;
    let read = |mut stream: Box<dyn Read + Send>| -> std::io::Result<Vec<u8>> {
        let mut data = Vec::new();
        (&mut stream).take(512 * 1024).read_to_end(&mut data)?;
        std::io::copy(&mut stream, &mut std::io::sink())?;
        Ok(data)
    };
    let out = child.stdout.take().unwrap();
    let log = child.stderr.take().unwrap();
    thread::scope(|scope| {
        let out = scope.spawn(move || read(Box::new(out)));
        let log = scope.spawn(move || read(Box::new(log)));
        loop {
            match child.try_wait() {
                Ok(Some(status)) if status.success() => break,
                Ok(Some(_)) => {
                    return Err(CliError::value(
                        "The annotation video could not be decoded.",
                    ));
                }
                Ok(None) if Instant::now() < deadline => thread::sleep(Duration::from_millis(2)),
                _ => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(CliError::runtime("Annotation review timed out."));
                }
            }
        }
        let error = |_| CliError::runtime("Could not read the decoded video.");
        Ok((out.join().map_err(error)??, log.join().map_err(error)??))
    })
}

pub(super) fn duration(movie: &Path, deadline: Instant) -> Result<f64, CliError> {
    let (bytes, _) = decode(
        tool("ffprobe")
            .args(["-v", "error"])
            .args(INPUT)
            .args([
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=duration:format=duration",
                "-of",
                "json",
            ])
            .arg(movie),
        deadline,
    )?;
    let data: Value =
        serde_json::from_slice(&bytes).map_err(|_| CliError::value("Invalid video metadata."))?;
    let stream = &data["streams"][0];
    if stream.is_null() {
        return Err(CliError::value("This annotation has no video."));
    }
    [&stream["duration"], &data["format"]["duration"]]
        .iter()
        .find_map(|v| v.as_str()?.parse::<f64>().ok())
        .filter(|v| v.is_finite() && *v > 0.)
        .map(|v| v.min(MAX_SECONDS))
        .ok_or_else(|| CliError::value("Invalid video duration."))
}

fn timed(items: &Value) -> impl Iterator<Item = (f64, f64, &str)> {
    items.as_array().into_iter().flatten().filter_map(|row| {
        let start = row["start"]
            .as_f64()
            .filter(|n| (0.0..=MAX_SECONDS).contains(n))?;
        Some((
            start,
            row["end"]
                .as_f64()
                .filter(|n| (start..=MAX_SECONDS).contains(n))
                .unwrap_or(start),
            row["text"].as_str()?,
        ))
    })
}

fn moment(transcript: &Value, at: &str) -> Result<f64, CliError> {
    if let Ok(Some(ms)) = parse_offset(Some(at)) {
        return Ok(ms as f64 / 1000.);
    }
    let query = words(at);
    if !query.is_empty() {
        let tokens: Vec<_> = timed(&transcript["words"])
            .flat_map(|(t, _, s)| words(s).into_iter().map(move |w| (t, w)))
            .collect();
        if let Some(hit) = tokens
            .windows(query.len())
            .find(|slice| slice.iter().map(|(_, w)| w).eq(&query))
        {
            return Ok(hit[0].0);
        }
        for (time, _, text) in timed(&transcript["segments"]) {
            if words(text).windows(query.len()).any(|s| s == query) {
                return Ok(time);
            }
        }
    }
    Err(CliError::value(
        "Use a timestamp or a phrase in the timed narration.",
    ))
}

fn crop(events: &Value, mark: i64) -> Result<String, CliError> {
    let (mut left, mut right, mut bottom, mut top) = (1f64, 0f64, 1f64, 0f64);
    for row in events
        .as_array()
        .into_iter()
        .flatten()
        .filter(|r| r["stroke"] == mark && r["clear"] != true)
    {
        for p in [&row["from"], &row["to"]] {
            let (Some(x), Some(y)) = (p[0].as_f64(), p[1].as_f64()) else {
                continue;
            };
            left = left.min(x);
            right = right.max(x);
            bottom = bottom.min(y);
            top = top.max(y);
        }
    }
    if left > right || bottom > top {
        return Err(CliError::value("The selected stroke has no points."));
    }
    let axis = |low: f64, high: f64| {
        let size = (high - low + 0.16).clamp(0.35, 1.);
        (((low + high - size) / 2.).clamp(0., 1. - size), size)
    };
    let (x, w) = axis(left, right);
    let (y, h) = axis(1. - top, 1. - bottom);
    Ok(format!(
        "crop=iw*{w:.8}:ih*{h:.8}:iw*{x:.8}:ih*{y:.8}:exact=1,"
    ))
}

fn samples(start: f64, span: f64, focus: f64, count: usize) -> Vec<f64> {
    let step = span / count as f64;
    let mut times: Vec<_> = (0..count)
        .map(|i| start + (i as f64 + 0.25) * step)
        .collect();
    // One frame means the requested instant. With more cells, replace the
    // nearest sample, retaining chronological context on either side.
    let index = (((focus - start) / step - 0.25).round() as usize).min(count - 1);
    times[index] = focus;
    times
}

// MPEG decode order can differ from presentation order. Read packet metadata
// once per sheet, merging adjacent windows. No full-resolution frames here.
fn presentation_times(
    movie: &Path,
    samples: &mut Vec<f64>,
    deadline: Instant,
) -> Result<(), CliError> {
    let mut windows = Vec::<(f64, f64)>::new();
    for &t in samples.iter() {
        if let Some((_, end)) = windows.last_mut().filter(|(_, end)| *end >= t) {
            *end = t + 1.;
        } else {
            windows.push(((t - 0.5).max(0.), t + 1.));
        }
    }
    let intervals = windows
        .iter()
        .map(|(start, end)| format!("{start:.6}%{end:.6}"))
        .collect::<Vec<_>>()
        .join(",");
    let (data, _) = decode(
        tool("ffprobe")
            .args(["-v", "error"])
            .args(INPUT)
            .args([
                "-select_streams",
                "v:0",
                "-read_intervals",
                &intervals,
                "-show_entries",
                "packet=pts_time:format=start_time",
                "-of",
                "compact=p=1:nk=1",
            ])
            .arg(movie),
        deadline,
    )?;
    let mut pts = Vec::new();
    let mut origin = None;
    for row in String::from_utf8_lossy(&data).lines() {
        let mut fields = row.split('|');
        let kind = fields.next();
        let Some(value) = fields
            .next()
            .and_then(|v| v.parse::<f64>().ok())
            .filter(|v| v.is_finite())
        else {
            continue;
        };
        match kind {
            Some("packet") => pts.push(value),
            Some("format") => origin = Some(value),
            _ => {}
        }
    }
    // Never use an incomplete index if the bounded probe output was truncated.
    let Some(origin) = origin else { return Ok(()) };
    pts.sort_unstable_by(f64::total_cmp);
    for t in samples.iter_mut() {
        let index = pts.partition_point(|v| *v <= *t + origin + 0.000001);
        if index > 0 {
            *t = (pts[index - 1] - origin).max(0.);
        }
    }
    samples.dedup();
    Ok(())
}

fn narration(transcript: &Value, start: f64, end: f64) -> String {
    // A broad segment can contain a long pause. Never fill that pause with
    // the whole segment when more precise timings are available.
    let field = if timed(&transcript["words"]).next().is_some() {
        "words"
    } else {
        "segments"
    };
    timed(&transcript[field])
        .filter(|(a, b, _)| *a < end && *b >= start)
        .map(|(_, _, s)| s.trim())
        .collect::<Vec<_>>()
        .join(" ")
}

struct Frame {
    millis: u64,
    width: usize,
    height: usize,
    pixels: Vec<u8>,
}
fn preview(
    movie: &Path,
    time: f64,
    crop: &str,
    deadline: Instant,
) -> Result<Option<Frame>, CliError> {
    static INFO: LazyLock<Regex> = LazyLock::new(|| {
        Regex::new(r"\bn:\s*0\s+pts:\s*-?\d+\s+pts_time:(\S+)[^\n]*?\bs:(\d+)x(\d+)\b").unwrap()
    });
    let filter =
        format!("{crop}scale=420:248:force_original_aspect_ratio=decrease,format=rgb24,showinfo");
    let (pixels, log) = decode(
        tool("ffmpeg")
            .args([
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "info",
                "-copyts",
                "-start_at_zero",
                "-ss",
                &format!("{time:.6}"),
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
                "-vf",
                &filter,
                "-frames:v",
                "1",
                "-threads",
                "1",
                "-c:v",
                "rawvideo",
                "-fps_mode",
                "passthrough",
                "-f",
                "rawvideo",
                "pipe:1",
            ]),
        deadline,
    )?;
    let log = String::from_utf8_lossy(&log);
    let Some(m) = INFO.captures(&log) else {
        return Ok(None);
    };
    let t = m[1].parse::<f64>().unwrap_or(-1.);
    let width = m[2].parse::<usize>().unwrap_or(0);
    let height = m[3].parse::<usize>().unwrap_or(0);
    if !(0.0..=MAX_SECONDS).contains(&t)
        || !(1..=420).contains(&width)
        || !(1..=248).contains(&height)
        || pixels.len() != 3 * width * height
    {
        return Ok(None);
    }
    Ok(Some(Frame {
        millis: (t * 1000.).round() as u64,
        width,
        height,
        pixels,
    }))
}

fn write_sheet(path: &Path, frames: &[Frame]) -> Result<(), CliError> {
    let cols = frames.len().min(4);
    let width = WIDTH * cols;
    let height = HEIGHT * frames.len().div_ceil(cols);
    let mut data = [28u8, 33, 41].repeat(width * height);
    for (i, f) in frames.iter().enumerate() {
        let x = i % cols * WIDTH + (WIDTH - f.width) / 2;
        let y = i / cols * HEIGHT + (HEIGHT - f.height) / 2;
        for (line, src) in f.pixels.chunks_exact(3 * f.width).enumerate() {
            let pos = ((y + line) * width + x) * 3;
            data[pos..pos + src.len()].copy_from_slice(src);
        }
    }
    write_png(path, width, height, &data)
}

pub(super) fn write_png(
    path: &Path,
    width: usize,
    height: usize,
    data: &[u8],
) -> Result<(), CliError> {
    let mut file = BufWriter::new(File::create_new(path)?);
    let mut encoder = png::Encoder::new(&mut file, width as u32, height as u32);
    encoder.set_color(png::ColorType::Rgb);
    encoder.set_compression(png::Compression::Fast);
    let error = |e: png::EncodingError| CliError::runtime(e.to_string());
    let mut writer = encoder.write_header().map_err(error)?;
    writer.write_image_data(data).map_err(error)?;
    writer.finish().map_err(error)?;
    file.flush()?;
    Ok(())
}

pub(super) fn output_parent(
    store: &SessionStore,
    movie: &Path,
    output: Option<PathBuf>,
) -> Result<PathBuf, CliError> {
    let parent = output.unwrap_or_else(std::env::temp_dir).canonicalize()?;
    if !parent.is_dir()
        || parent.starts_with(store.root.canonicalize()?)
        || parent.starts_with(
            movie
                .parent()
                .ok_or_else(|| CliError::value("Invalid video path."))?,
        )
    {
        return Err(CliError::value(
            "Choose an output folder outside the capture and Session library.",
        ));
    }
    Ok(parent)
}

pub fn run(store: &SessionStore, args: &[String], json_out: bool) -> Result<(), CliError> {
    let usage = || CliError::usage(USAGE);
    let (mut id, mut at, mut mark, mut full, mut span, mut count, mut output) =
        (None, None, None, false, 2f64, 12usize, None);
    let mut iter = args.iter().map(String::as_str);
    while let Some(key) = iter.next() {
        let (key, value) = key
            .split_once('=')
            .map_or((key, None), |(k, v)| (k, Some(v)));
        let mut take = || value.or_else(|| iter.next()).ok_or_else(usage);
        match key {
            "--json" if value.is_none() => {}
            "--full" if value.is_none() => full = true,
            "--at" if at.is_none() => at = Some(take()?),
            "--mark" if mark.is_none() => mark = Some(take()?.parse::<i64>().map_err(|_| usage())?),
            "--span" => span = take()?.parse().map_err(|_| usage())?,
            "--frames" => count = take()?.parse().map_err(|_| usage())?,
            "--output" => output = Some(PathBuf::from(take()?)),
            arg if !arg.starts_with('-') && id.is_none() => id = Some(arg),
            _ => return Err(usage()),
        }
    }
    if at.is_some() == mark.is_some()
        || !(1..=48).contains(&count)
        || !(0.2..=MAX_SECONDS).contains(&span)
    {
        return Err(usage());
    }
    let detail = annotation_detail(store, id.unwrap_or("latest"), true)?;
    let doc = capture_document(&detail)?;
    let transcript = &doc["annotation"]["transcript"];
    let movie = Path::new(
        detail["videoPath"]
            .as_str()
            .ok_or_else(|| CliError::value("This annotation has no video available."))?,
    )
    .canonicalize()?;
    let parent = output_parent(store, &movie, output)?;
    let deadline = Instant::now() + Duration::from_secs(45);
    let duration = duration(&movie, deadline)?;
    let (focus, center, region) = if let Some(mark) = mark {
        let stroke = stroke_times(&doc)
            .into_iter()
            .find(|s| s["stroke"] == mark)
            .ok_or_else(|| CliError::value("Stroke not found."))?;
        let start = stroke["start"].as_f64().ok_or_else(usage)?;
        let end = stroke["end"].as_f64().ok_or_else(usage)?;
        span = span.max(end - start + 1.);
        (
            start,
            (start + end) * 0.5,
            if full {
                String::new()
            } else {
                crop(&doc["annotation"]["events"], mark)?
            },
        )
    } else {
        let at = moment(transcript, at.unwrap())?;
        (at, at, String::new())
    };
    if focus > duration {
        return Err(CliError::value(
            "The selected moment is beyond the end of the video.",
        ));
    }
    span = span.min(duration);
    let start = (center - span / if mark.is_some() { 2. } else { 4. }).clamp(0., duration - span);
    let end = start + span;
    let mut times = samples(start, span, focus, count);
    presentation_times(&movie, &mut times, deadline)?;
    let mut frames = Vec::with_capacity(count);
    // Bound concurrent decoders and keep ordering independent of completion order.
    for pair in times.chunks(2) {
        thread::scope(|scope| -> Result<(), CliError> {
            let first = scope.spawn(|| preview(&movie, pair[0], &region, deadline));
            let second = if pair.len() == 2 {
                preview(&movie, pair[1], &region, deadline)?
            } else {
                None
            };
            frames.extend(
                first
                    .join()
                    .map_err(|_| CliError::runtime("Video decoder stopped."))??,
            );
            frames.extend(second);
            Ok(())
        })?;
    }
    if frames.is_empty()
        || (frames.len() < count
            && focus >= duration - 0.1
            && frames
                .last()
                .is_some_and(|f| f.millis as f64 / 1000. < focus - 0.1))
    {
        for back in [0.04, 0.12, 0.5, 1.] {
            if let Some(frame) = preview(&movie, (focus - back).max(0.), &region, deadline)? {
                frames.push(frame);
                break;
            }
        }
    }
    frames.sort_by_key(|f| f.millis);
    frames.dedup_by_key(|f| f.millis);
    if frames.is_empty() {
        return Err(CliError::value(
            "No frames could be decoded around that moment.",
        ));
    }
    let folder = parent.join(format!("jaro-annotation-{}", Uuid::new_v4()));
    crate::zoom::create_output(&folder)?;
    let path = folder.join("contact-sheet.png");
    if let Err(e) = write_sheet(&path, &frames) {
        let _ = fs::remove_file(&path);
        let _ = fs::remove_dir(&folder);
        return Err(e);
    }
    let narration = narration(transcript, start, end);
    let times: Vec<_> = frames.iter().map(|f| f.millis as f64 / 1000.).collect();
    if json_out {
        let mut result = json!({"id":detail["id"],"path":path,"from":(start*1000.).round()/1000.,"to":(end*1000.).round()/1000.,"frames":times,"narration":narration});
        if let Some(n) = mark {
            result["stroke"] = json!(n);
        }
        println!("{result}");
    } else {
        println!("{}", path.display());
        println!(
            "Frame times {}",
            times
                .iter()
                .map(|s| format!("{s:.3}s"))
                .collect::<Vec<_>>()
                .join(", ")
        );
        if !narration.is_empty() {
            println!("{narration}");
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn always_includes_exact_target() {
        for n in 1..=48 {
            for target in [0., 0.05, 0.5, 1.2, 1.99, 2.] {
                let t = samples(0., 2., target, n);
                assert!(t.contains(&target) && t.is_sorted());
            }
        }
    }
    #[test]
    fn pause_inside_segment_has_no_caption() {
        let t = json!({"words":[{"text":"start","start":1.0,"end":1.5},{"text":"end","start":4.0,"end":4.5}],
                       "segments":[{"text":"start end","start":1.0,"end":4.5}]});
        assert_eq!(narration(&t, 2., 3.), "");
        assert_eq!(narration(&t, 1., 2.), "start");
    }
    #[test]
    fn phrase_can_cross_word_boundaries() {
        let transcript =
            json!({"words":[{"text":"Café","start":1.3},{"text":"chart.","start":1.7}]});
        assert_eq!(moment(&transcript, "cafe chart").unwrap(), 1.3);
    }
}
