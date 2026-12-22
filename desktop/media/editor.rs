//! Private editor worker. The host resolves trusted library media and the native
//! file picker. Never accept raw filter expressions or a shell command.
use std::{
    env,
    ffi::OsString,
    io::{Read, Write},
    path::{Path, PathBuf},
    process::{Command, Stdio},
};

type Result<T> = std::result::Result<T, &'static str>;
const INPUT: [&str; 4] = [
    "-protocol_whitelist",
    "file,pipe",
    "-format_whitelist",
    "mov",
];
fn codec(name: &str) -> Command {
    let bundled = env::current_exe()
        .ok()
        .map(|p| p.with_file_name(format!("{name}{}", env::consts::EXE_SUFFIX)));
    let mut command = Command::new(
        bundled
            .filter(|p| p.is_file())
            .unwrap_or_else(|| PathBuf::from(name)),
    );
    command.stdin(Stdio::null()).args(["-v", "error"]);
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        command.creation_flags(0x08000000);
    }
    command
}
#[derive(Default)]
struct Movie {
    w: u32,
    h: u32,
    seconds: f64,
    tracks: Vec<String>,
    camera: Option<(u32, u32)>,
}
impl Movie {
    fn split(&self) -> Option<(usize, usize)> {
        let index = |label| self.tracks.iter().position(|name| name == label);
        Some((index("Microphone")?, index("Computer audio")?))
    }
    fn probe(path: &Path) -> Result<Self> {
        if !path.is_absolute() || !path.is_file() {
            return Err("Choose a local video file.");
        }
        let mut probe = codec("ffprobe")
            .args(INPUT)
            .args([
                "-show_entries",
                "stream=codec_type,width,height:stream_tags=handler_name:format=duration",
                "-of",
                "compact=p=1:nk=0",
            ])
            .arg(path)
            .stdout(Stdio::piped())
            .spawn()
            .map_err(|_| "Video probe unavailable.")?;
        let mut data = Vec::new();
        let read = probe
            .stdout
            .take()
            .unwrap()
            .take(65537)
            .read_to_end(&mut data);
        if !probe.wait().is_ok_and(|s| s.success()) || read.is_err() || data.len() > 65536 {
            return Err("Could not read the video.");
        }
        let mut movie = Self::default();
        let mut videos = 0;
        for line in String::from_utf8_lossy(&data).lines() {
            let field = |key: &str| {
                line.split('|')
                    .find_map(|x| x.strip_prefix(key))
                    .unwrap_or("")
            };
            if line.starts_with("format|") {
                movie.seconds = field("duration=").parse().unwrap_or_default();
            }
            if !line.starts_with("stream|") {
                continue;
            }
            match field("codec_type=") {
                "video" => {
                    let w = field("width=").parse().unwrap_or_default();
                    let h = field("height=").parse().unwrap_or_default();
                    if videos == 0 {
                        movie.w = w;
                        movie.h = h;
                    } else if videos == 1
                        && field("tag:handler_name=") == "Jaro Camera"
                        && (2..=4096).contains(&w)
                        && (2..=4096).contains(&h)
                    {
                        movie.camera = Some((w, h));
                    }
                    videos += 1;
                }
                "audio" => movie.tracks.push(field("tag:handler_name=").to_owned()),
                _ => {}
            }
        }
        if movie.w < 2
            || movie.h < 2
            || u64::from(movie.w) * u64::from(movie.h) > 8192 * 4320
            || !movie.seconds.is_finite()
            || movie.seconds <= 0.
        {
            return Err("Invalid or oversized video.");
        }
        Ok(movie)
    }
}
struct Edit {
    start: u32,
    end: u32,
    volume: u32,
    mic: u32,
    system: u32,
    zoom: u32,
    x: u32,
    y: u32,
    saturation: u32,
    brightness: i32,
    mask: [u32; 6],
    layers: Vec<[u32; 7]>,
    corner: u32,
    size: u32,
}
impl Edit {
    fn parse(args: &[OsString]) -> Result<Self> {
        let mut iter = args.iter();
        let mut get = |min: i32, max: i32| {
            iter.next()
                .and_then(|arg| arg.to_str()?.parse::<i32>().ok())
                .filter(|n| (min..=max).contains(n))
                .ok_or("Invalid edit value.")
        };
        let start = get(0, 10802000)? as u32;
        let end = get(start as i32 + 500, 10802000)? as u32;
        let mut e = Self {
            layers: Vec::new(),
            start,
            end,
            volume: get(0, 200)? as u32,
            mic: get(0, 200)? as u32,
            system: get(0, 200)? as u32,
            zoom: get(100, 400)? as u32,
            x: get(0, 100)? as u32,
            y: get(0, 100)? as u32,
            saturation: get(0, 200)? as u32,
            brightness: get(-50, 50)?,
            mask: [
                get(0, 100)? as u32,
                get(0, 100)? as u32,
                get(0, 100)? as u32,
                get(0, 100)? as u32,
                get(0, 10802000)? as u32,
                get(0, 10802000)? as u32,
            ],
            corner: get(0, 4)? as u32,
            size: get(10, 50)? as u32,
        };
        let [x, y, w, h, a, b] = e.mask;
        if x + w > 100 || y + h > 100 || (w > 0 && (h == 0 || b <= a || a < start || b > end)) {
            return Err("Choose a mask inside the selected clip.");
        }
        for item in iter {
            // Each layer is x, y, width, height, start ms, end ms, style.
            let error = "Invalid video effect.";
            let mut parts = item.to_str().ok_or(error)?.split(',');
            let mut layer = [0u32; 7];
            for n in &mut layer {
                *n = parts.next().ok_or(error)?.parse().map_err(|_| error)?;
            }
            let [x, y, w, h, a, b, style] = layer;
            if parts.next().is_some()
                || e.layers.len() >= 12
                || style > 1
                || w == 0
                || h == 0
                || x.saturating_add(w) > 100
                || y.saturating_add(h) > 100
                || a < start
                || a >= b
                || b > end
            {
                return Err(error);
            }
            e.layers.push(layer);
        }
        Ok(e)
    }
    fn video(&self, movie: &Movie, camera: Option<&Movie>, embedded: bool) -> Result<String> {
        let (w, h) = (movie.w & !1, movie.h & !1);
        let (cw, ch) = (
            (w * 100 / self.zoom & !1).max(2),
            (h * 100 / self.zoom & !1).max(2),
        );
        let (left, top) = ((w - cw) * self.x / 100 & !1, (h - ch) * self.y / 100 & !1);
        let mut graph = format!("[0:v:0]crop={cw}:{ch}:{left}:{top}");
        if self.zoom != 100 {
            graph += &format!(",scale={w}:{h}:flags=bicubic");
        }
        if self.saturation != 100 || self.brightness != 0 {
            graph += &format!(
                ",hue=s={}:b={}",
                self.saturation as f64 / 100.,
                self.brightness as f64 / 10.
            );
        }
        if embedded || camera.is_some() {
            let track = if embedded { "0:v:1" } else { "1:v:0" };
            let (cam_w, cam_h) = if embedded {
                movie.camera.ok_or("No recorded camera.")?
            } else {
                let cam = camera.ok_or("No camera file.")?;
                (cam.w, cam.h)
            };
            let factor =
                (w as f64 / cam_w as f64).min(h as f64 / cam_h as f64) * self.size as f64 / 100.;
            let (width, height) = (
                ((cam_w as f64 * factor) as u32 & !1).max(2),
                ((cam_h as f64 * factor) as u32 & !1).max(2),
            );
            let pad = (w.min(h) / 40).max(1);
            let x = if matches!(self.corner, 1 | 3) {
                pad
            } else {
                w.saturating_sub(width + pad)
            };
            let y = if self.corner <= 2 {
                pad
            } else {
                h.saturating_sub(height + pad)
            };
            graph += &format!(
                "[base];[{track}]scale={width}:{height},setsar=1[cam];[base][cam]overlay={x}:{y}:eof_action=pass:repeatlast=0"
            );
        }
        let [mx, my, mw, mh, ma, mb] = self.mask;
        let current = (mw > 0).then_some([mx, my, mw, mh, ma, mb, 0]);
        for [x, y, mw, mh, a, b, style] in self.layers.iter().copied().chain(current) {
            let brush = if style == 0 {
                "black:t=fill"
            } else {
                "yellow:t=4"
            };
            let left = x * w / 100;
            let top = y * h / 100;
            let width = ((x + mw) * w).div_ceil(100) - left;
            let height = ((y + mh) * h).div_ceil(100) - top;
            graph += &format!(
                ",drawbox=x={left}:y={top}:w={width}:h={height}:color={brush}:enable='between(t,{},{})'",
                (a - self.start) as f64 / 1000.,
                (b - self.start) as f64 / 1000.
            );
        }
        Ok(graph + ",format=yuv420p[v]")
    }
    fn audio(&self, movie: &Movie) -> Option<String> {
        if movie.tracks.is_empty() || self.volume == 0 {
            return None;
        }
        let gain = self.volume as f64 / 100.;
        if let Some((mic, system)) = movie.split() {
            if self.mic == 0 && self.system == 0 {
                return None;
            }
            let m = gain * self.mic as f64 / 200.;
            let s = gain * self.system as f64 / 200.;
            Some(format!(
                "[0:a:{mic}]aresample=48000:async=1:first_pts=0,volume={m}[mic];[0:a:{system}]aresample=48000:async=1:first_pts=0,volume={s}[sys];[mic][sys]amix=inputs=2:normalize=0:duration=longest[a]"
            ))
        } else {
            Some(format!("[0:a:0]volume={gain}[a]"))
        }
    }
}
// Keep the two encoded videos intact. A positive timestamp offset accounts
// for the first camera frame arriving after the start of screen capture.
fn attach_camera(args: &[OsString]) -> Result<()> {
    let [screen, camera, narration, target, offset] = args else {
        return Err("Invalid camera inputs.");
    };
    let target = Path::new(target);
    let movie = Movie::probe(Path::new(screen))?;
    Movie::probe(Path::new(camera))?;
    let delay = offset
        .to_str()
        .and_then(|v| v.parse::<u32>().ok())
        .ok_or("Invalid camera start.")?;
    if delay > 30000
        || delay as f64 >= movie.seconds * 1000.
        || !target.is_absolute()
        || target.exists()
    {
        return Err("Invalid camera timing or target.");
    }
    let mut ff = codec("ffmpeg");
    ff.args(["-nostdin", "-n"])
        .args(INPUT)
        .arg("-i")
        .arg(screen)
        .args(INPUT)
        .args(["-itsoffset", &format!("{:.3}", delay as f64 / 1000.), "-i"])
        .arg(camera);
    let voice = narration != "-";
    if voice {
        if !Path::new(narration).is_absolute() || !Path::new(narration).is_file() {
            return Err("Missing narration.");
        }
        ff.args(["-protocol_whitelist", "file", "-f", "wav", "-i"])
            .arg(narration);
    }
    ff.args([
        "-map",
        "0:v:0",
        "-map",
        "1:v:0",
        "-c:v",
        "copy",
        "-disposition:v:0",
        "default",
        "-disposition:v:1",
        "0",
        "-metadata:s:v:1",
        "handler_name=Jaro Camera",
    ]);
    match (voice, !movie.tracks.is_empty()) {
        (true, true) => {
            ff.args(["-filter_complex",
             "[0:a:0]aresample=48000:async=1:first_pts=0[sys];[2:a:0]aresample=48000:async=1:first_pts=0[mic];[sys][mic]amix=inputs=2:duration=longest,apad[mix]",
             "-map","[mix]","-map","2:a:0","-map","0:a:0","-filter:a:1","apad","-filter:a:2","apad",
             "-metadata:s:a:0","handler_name=Combined audio","-metadata:s:a:1","handler_name=Microphone",
             "-metadata:s:a:2","handler_name=Computer audio","-disposition:a:0","default",
             "-disposition:a:1","0","-disposition:a:2","0","-c:a","aac"]);
        }
        (true, false) => {
            ff.args(["-map", "2:a:0", "-af", "apad", "-c:a", "aac"]);
        }
        (false, true) => {
            ff.args(["-map", "0:a:0", "-c:a", "copy"]);
        }
        (false, false) => {}
    }
    ff.args([
        "-t",
        &format!("{:.6}", movie.seconds),
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
    ])
    .arg(target);
    execute(ff)
}

fn run() -> Result<()> {
    let mut args: Vec<_> = env::args_os().skip(1).collect();
    let preview = args.first().is_some_and(|arg| arg == "--preview");
    if preview {
        args.remove(0);
    }
    if args.first().is_some_and(|a| a == "--attach-camera") {
        return attach_camera(&args[1..]);
    }
    let source = Path::new(args.first().ok_or("Missing source.")?);
    let movie = Movie::probe(source)?;
    if args.len() == 2 && args[1] == "--inspect" {
        println!(
            r#"{{"duration":{},"split":{},"audio":{},"camera":{}}}"#,
            (movie.seconds * 1000.).floor() as u64,
            movie.split().is_some(),
            !movie.tracks.is_empty(),
            movie.camera.is_some()
        );
        return Ok(());
    }
    if args.len() == 1 {
        println!(
            "{{\"split\":{},\"audio\":{}{}}}",
            movie.split().is_some(),
            !movie.tracks.is_empty(),
            if movie.camera.is_some() {
                ",\"camera\":true"
            } else {
                ""
            }
        );
        return Ok(());
    }
    if !(22..=34).contains(&args.len()) {
        return Err("Invalid editor arguments.");
    }
    let target = Path::new(&args[1]);
    if !target.is_absolute() || target.exists() {
        return Err("Choose a new output file.");
    }
    let encoder = args[2].to_str().ok_or("Invalid encoder.")?;
    let edits = Edit::parse(&args[4..])?;
    if edits.end as f64 > movie.seconds * 1000. + 1. {
        return Err("The selection is outside the recording.");
    }
    let mut ff = codec("ffmpeg");
    let mut input = |p: &Path| {
        ff.args(INPUT)
            .args([
                "-threads",
                "4",
                "-ss",
                &format!("{:.3}", edits.start as f64 / 1000.),
                "-i",
            ])
            .arg(p);
    };
    input(source);
    let embedded = edits.corner != 0 && args[3] == "@recorded";
    let camera = if edits.corner != 0 && !embedded {
        let p = Path::new(&args[3]);
        let cam = Movie::probe(p)?;
        if cam.seconds * 1000. <= edits.start as f64 {
            return Err("The camera video ends before this clip begins.");
        }
        input(p);
        Some(cam)
    } else {
        None
    };
    let mut graph = edits.video(&movie, camera.as_ref(), embedded)?;
    let audio = edits.audio(&movie);
    if let Some(ref a) = audio {
        graph.push(';');
        graph += a;
    }
    ff.args([
        "-nostdin",
        "-n",
        "-filter_complex_threads",
        "4",
        "-filter_complex",
        &graph,
        "-map",
        "[v]",
    ]);
    if audio.is_some() {
        ff.args(["-map", "[a]", "-c:a", "aac", "-b:a", "160k"]);
    }
    let duration = edits.end - edits.start;
    let duration = if preview {
        duration.min(5000)
    } else {
        duration
    };
    ff.args([
        "-t",
        &format!("{:.3}", duration as f64 / 1000.),
        "-c:v",
        encoder,
        "-threads",
        "4",
    ]);
    match encoder {
        "h264_videotoolbox" => ff.args(["-allow_sw", "1", "-b:v", "8M"]),
        "libx264" => ff.args(["-preset", "veryfast", "-crf", "19"]),
        "h264_mf" => ff.args(["-pix_fmt", "nv12", "-b:v", "8M"]),
        "libopenh264" => ff.args(["-b:v", "8M"]),
        _ => return Err("Unsupported encoder."),
    };
    ff.args([
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
    ])
    .arg(target);
    execute(ff)
}

fn execute(mut ff: Command) -> Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        let _ = ff.exec();
    }
    #[cfg(windows)]
    if ff.status().is_ok_and(|s| s.success()) {
        return Ok(());
    }
    Err("Could not export this video.")
}
fn main() {
    if let Err(message) = run() {
        let _ = writeln!(std::io::stderr(), "{message}");
        std::process::exit(1)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn options() -> Vec<OsString> {
        "1000 3000 100 0 100 200 0 100 100 0 10 10 20 50 1400 2200 3 25"
            .split_whitespace()
            .map(Into::into)
            .collect()
    }
    #[test]
    fn bounded_numbers_and_masks() {
        for (index, value) in [
            (1, "1200"),
            (2, "-1"),
            (4, "NaN"),
            (6, "1;movie=external"),
            (10, "90"),
            (15, "3500"),
            (17, "51"),
        ] {
            let mut args = options();
            args[index] = value.into();
            assert!(Edit::parse(&args).is_err());
        }
    }
    #[test]
    fn layered_effects_are_bounded_and_relative_to_trim() {
        let mut args = options();
        for invalid in [
            "0,0,0,10,1000,2000,0",
            "20,0,4294967295,10,1000,2000,1",
            "0,0,1,1,999,2000,1",
            "0,0,1,1,1500,3001,0",
            "0,0,1,1,1500,2000,2",
            "0,0,1,1,1500,2000,0;movie=file",
            "1,2,3",
        ] {
            args.push(invalid.into());
            assert!(Edit::parse(&args).is_err());
            args.pop();
        }
        args.push("50,40,10,20,1200,2400,1".into());
        let graph = Edit::parse(&args)
            .unwrap()
            .video(
                &Movie {
                    w: 640,
                    h: 480,
                    ..Default::default()
                },
                None,
                false,
            )
            .unwrap();
        assert!(
            graph.contains("x=320:y=192:w=64:h=96:color=yellow:t=4:enable='between(t,0.2,1.4)'")
        );
        assert_eq!(graph.matches("drawbox=").count(), 2);
        args.extend(vec![args.last().unwrap().clone(); 12]);
        assert!(Edit::parse(&args).is_err());
    }
    #[test]
    fn order_independent_mixing_and_clip_relative_effects() {
        let e = Edit::parse(&options()).unwrap();
        let movie = Movie {
            w: 1280,
            h: 720,
            seconds: 4.,
            camera: Some((640, 480)),
            tracks: vec![
                "Combined audio".into(),
                "Computer audio".into(),
                "Microphone".into(),
            ],
        };
        let graph = e.video(&movie, None, true).unwrap();
        assert!(graph.contains("[0:v:1]"));
        assert!(graph.contains("crop=640:360:0:360") && graph.contains("between(t,0.4,1.2)"));
        let audio = e.audio(&movie).unwrap();
        assert!(
            audio.starts_with("[0:a:2]")
                && audio.contains("volume=0[mic]")
                && audio.contains("volume=0.5[sys]")
                && !audio.contains("[0:a:0]")
        );
    }
}
