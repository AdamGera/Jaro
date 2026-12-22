//! `transcribe-cpp` session owner for local offline inference:
//! - Keeps immutable GGUF weights resident (with ggml's 3-minute Metal residency
//!   heartbeat) while dropping & recreating the native `Session` around every
//!   run and stream so input-sized scratch buffers never stay pinned.
//! - Uses `n_threads = 1` on GPU/iGPU so CPU workers never stall per-token decode.
//! - Skips vocabulary prompts during warm-ups (prevents Qwen3-ASR/Rumble-2-Flash
//!   from echoing terms on silence).
//! - Probes & prewarms streaming graphs with 8 s of silence on load so Metal
//!   compiles every window shape before the first dictation.

use std::borrow::Cow;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use anyhow::{Context, Result, bail};
use transcribe_cpp::{
    Backend, CancelToken, DeviceType, Feature, Model, ModelOptions, ParakeetBufferedStreamOptions,
    RunOptions, Session, SessionOptions, Stream, StreamExtension, StreamOptions, TimestampKind,
    Transcript,
};

use crate::gguf_header::StreamMenus;
use crate::pause_segmenter::{SAMPLE_RATE, chunk_ranges};

unsafe extern "C" {
    fn transcribe_jaro_set_ln_post_capture(enable: bool);
    fn transcribe_jaro_get_ln_post(out_frames: *mut i32, out_dim: *mut i32) -> *const f32;
    fn transcribe_jaro_clear_ln_post();
}

struct LnPostCaptureGuard;

impl LnPostCaptureGuard {
    fn start() -> Self {
        unsafe {
            transcribe_jaro_clear_ln_post();
            transcribe_jaro_set_ln_post_capture(true);
        }
        Self
    }

    fn take(&self) -> (usize, usize, Vec<f32>) {
        let mut frames: i32 = 0;
        let mut dim: i32 = 0;
        let ptr = unsafe { transcribe_jaro_get_ln_post(&mut frames, &mut dim) };
        if ptr.is_null() || frames <= 0 || dim <= 0 {
            return (0, 0, Vec::new());
        }
        let f = frames as usize;
        let d = dim as usize;
        let slice = unsafe { std::slice::from_raw_parts(ptr, f * d) };
        let data = slice.to_vec();
        unsafe { transcribe_jaro_clear_ln_post() };
        (f, d, data)
    }
}

impl Drop for LnPostCaptureGuard {
    fn drop(&mut self) {
        unsafe {
            transcribe_jaro_set_ln_post_capture(false);
            transcribe_jaro_clear_ln_post();
        }
    }
}

#[derive(Clone, Debug, Default)]
pub struct OfflineOutput {
    pub text: String,
    pub language: Option<String>,
    pub words: Vec<TimedWord>,
    pub ln_post_frames: usize,
    pub ln_post_dim: usize,
    pub ln_post: Vec<f32>,
}

#[derive(Clone, Debug, serde::Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TimedWord {
    text: String,
    start_ms: i64,
    end_ms: i64,
}

/// 8 s of silence reaches every buffered stream window shape (including 5.6 s
/// left context on Parakeet Unified English) so Metal compiles all shaders at load.
const STREAM_PREWARM_SAMPLES: usize = 8 * SAMPLE_RATE;

/// A run within 60 s leaves Metal weights hot (ggml keeps them resident for 3 min).
const RECENT_RUN: Duration = Duration::from_secs(60);

/// Default max single-window clip length (25 s) for chunked offline runs.
const DEFAULT_MAX_CHUNK_SAMPLES: usize = 25 * SAMPLE_RATE;

/// Parakeet needs >= 1 s of audio + slight trailing silence for closing punctuation.
const MIN_PARAKEET_SAMPLES: usize = SAMPLE_RATE;
const PARAKEET_TRAILING_SILENCE: usize = SAMPLE_RATE / 4; // 250 ms

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RunKind {
    Transcript,
    Warmup,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum VocabularySlot {
    Bias,
    Prompt(usize),
    None,
}

impl VocabularySlot {
    fn of(model: &Model) -> Self {
        let arch = model.arch();
        if arch == "parakeet"
            && model.accepts_ext(
                transcribe_cpp::ExtSlot::Run,
                transcribe_cpp::sys::TRANSCRIBE_EXT_KIND_PARAKEET_VOCABULARY,
            )
        {
            return Self::Bias;
        }
        if !model.supports(Feature::ContextPrompt) {
            return Self::None;
        }
        match arch.as_str() {
            "whisper" => Self::Prompt(600),
            "qwen3_asr" => Self::Prompt(1_200),
            _ => Self::None,
        }
    }
}

#[allow(dead_code)]
#[derive(Clone, Debug)]
pub struct ModelInfo {
    pub path: PathBuf,
    pub architecture: String,
    pub variant: String,
    pub device_kind: String,
    pub device_name: String,
    pub weights_bytes: u64,
    pub native_streaming: bool,
    pub faster_live_text: bool,
    pub supports_language_detect: bool,
}

#[derive(Clone, Copy, Default)]
pub struct OfflineOptions {
    pub include_ln_post: bool,
    pub only_my_languages: bool,
}

fn language_code(code: &str) -> String {
    let primary = code
        .split(['-', '_'])
        .next()
        .unwrap_or("")
        .to_ascii_lowercase();
    match primary.as_str() {
        "nb" => "no".into(),
        "fil" => "tl".into(),
        "iw" => "he".into(),
        "in" => "id".into(),
        _ => primary,
    }
}

fn limit_languages(
    opts: &mut RunOptions,
    chosen: &[String],
    supported: &[String],
    mode: transcribe_cpp::AllowedLanguages,
    previous: Option<&str>,
) {
    use transcribe_cpp::AllowedLanguages;
    if mode == AllowedLanguages::None || chosen.len() < 2 {
        return;
    }
    let mut allowed = Vec::with_capacity(chosen.len().min(25));
    for code in chosen.iter().take(25) {
        let key = language_code(code);
        if let Some(found) = supported.iter().find(|item| language_code(item) == key)
            && !allowed.contains(found)
        {
            allowed.push(found.clone());
        }
    }
    if allowed.is_empty() {
        return;
    }
    opts.language = None;
    if mode == AllowedLanguages::Pick {
        opts.fallback_language = previous
            .and_then(|p| {
                allowed
                    .iter()
                    .find(|c| language_code(c) == language_code(p))
            })
            .or_else(|| allowed.first())
            .cloned();
    }
    opts.allowed_languages = Some(allowed);
}

pub struct GgufSession {
    last_language: Option<String>,
    supported_languages: Vec<String>,
    limit_mode: transcribe_cpp::AllowedLanguages,
    model: Model,
    session: Option<Session>,
    session_options: SessionOptions,
    base_options: RunOptions,
    last_run: Option<Instant>,
    vocabulary_slot: VocabularySlot,
    info: ModelInfo,
    stream_options: Option<StreamOptions>,
    stream_menus: Option<StreamMenus>,
    max_chunk_samples: usize,
}

impl GgufSession {
    pub fn load(path: &Path, faster_live_text: bool) -> Result<Self> {
        transcribe_cpp::disable_logging();

        let backend = preferred_backend();
        let model = Model::load_with(
            path,
            &ModelOptions {
                backend,
                ..Default::default()
            },
        )
        .or_else(|gpu_err| {
            if backend == Backend::Cpu {
                return Err(gpu_err);
            }
            tracing::warn!(%gpu_err, ?backend, "GPU backend load failed; falling back to CPU");
            Model::load_with(
                path,
                &ModelOptions {
                    backend: Backend::Cpu,
                    ..Default::default()
                },
            )
        })
        .with_context(|| format!("could not load GGUF model from {}", path.display()))?;

        let device = model.device()?;
        let session_options = session_options_for(device.device_type);
        let session = model.session_with(&session_options)?;
        let vocabulary_slot = VocabularySlot::of(&model);
        let architecture = model.arch();
        let variant = model.variant();
        let capabilities = model.capabilities()?;
        let weights_bytes = std::fs::metadata(path).map_or(0, |m| m.len());

        let base_options = RunOptions {
            timestamps: match capabilities.max_timestamp_kind {
                TimestampKind::Word | TimestampKind::Token => TimestampKind::Segment,
                other => other,
            },
            ..Default::default()
        };

        let max_chunk_samples = if capabilities.max_audio_ms > 0 {
            let cap = (capabilities.max_audio_ms as usize) * SAMPLE_RATE / 1_000;
            cap.clamp(10 * SAMPLE_RATE, 30 * SAMPLE_RATE)
        } else {
            DEFAULT_MAX_CHUNK_SAMPLES
        };

        let stream_menus = if architecture == "parakeet" {
            StreamMenus::read(path)
        } else {
            None
        };

        let info = ModelInfo {
            path: path.to_path_buf(),
            architecture,
            variant,
            device_kind: device.kind,
            device_name: device.description,
            weights_bytes,
            native_streaming: false,
            faster_live_text,
            supports_language_detect: capabilities.supports_language_detect,
        };

        let mut this = Self {
            last_language: None,
            supported_languages: capabilities.languages,
            limit_mode: capabilities.allowed_languages,
            model,
            session: Some(session),
            session_options,
            base_options,
            last_run: None,
            vocabulary_slot,
            info,
            stream_options: None,
            stream_menus,
            max_chunk_samples,
        };

        this.probe_stream(faster_live_text);
        if !this.info.native_streaming {
            // Warm offline graph once at load so shaders are compiled before first dictation.
            let _ = this.prewarm(true);
        }

        tracing::info!(
            arch = %this.info.architecture,
            variant = %this.info.variant,
            device = %this.info.device_kind,
            weights_mb = this.info.weights_bytes / (1024 * 1024),
            streaming = this.info.native_streaming,
            faster_live_text = this.info.faster_live_text,
            "loaded GGUF speech model"
        );

        Ok(this)
    }

    pub fn info(&self) -> &ModelInfo {
        &self.info
    }

    pub fn is_warm(&self) -> bool {
        self.last_run
            .is_some_and(|last| last.elapsed() < RECENT_RUN)
    }

    pub fn stream_options(&self) -> Option<&StreamOptions> {
        self.stream_options.as_ref()
    }

    pub fn set_faster_live_text(&mut self, faster: bool) {
        if self.info.faster_live_text == faster {
            return;
        }
        self.info.faster_live_text = faster;
        if self.info.architecture == "parakeet" && self.stream_options.is_some() {
            self.probe_stream(faster);
        }
    }

    fn probe_stream(&mut self, faster: bool) {
        let caps_ok = self
            .model
            .capabilities()
            .is_ok_and(|c| c.supports_streaming);
        if !caps_ok {
            self.stream_options = None;
            self.info.native_streaming = false;
            return;
        }
        let is_gpu = self
            .model
            .device()
            .is_ok_and(|d| matches!(d.device_type, DeviceType::Gpu | DeviceType::Igpu));
        let force = std::env::var("JARD_FORCE_STREAMING").ok().as_deref() == Some("1");
        if !is_gpu && !force {
            self.stream_options = None;
            self.info.native_streaming = false;
            return;
        }

        let requested = if faster {
            self.stream_menus
                .as_ref()
                .and_then(StreamMenus::faster_ms)
                .map(|(chunk_ms, right_ms)| StreamOptions {
                    family: Some(StreamExtension::ParakeetBuffered(
                        ParakeetBufferedStreamOptions {
                            left_ms: None,
                            chunk_ms: Some(chunk_ms),
                            right_ms: Some(right_ms),
                        },
                    )),
                    ..Default::default()
                })
                .unwrap_or_default()
        } else {
            StreamOptions::default()
        };

        let started = Instant::now();
        let mut chosen = requested;
        let mut probe = self.probe_silence(&chosen);
        if probe.is_err() && chosen.family.is_some() {
            tracing::warn!(
                "requested faster stream geometry rejected; falling back to model default"
            );
            chosen = StreamOptions::default();
            probe = self.probe_silence(&chosen);
        }

        match probe {
            Ok(()) => {
                self.stream_options = Some(chosen);
                self.info.native_streaming = true;
                tracing::info!(
                    prewarm_ms = started.elapsed().as_millis(),
                    faster,
                    "streaming transcription probed and prewarmed"
                );
            }
            Err(error) => {
                tracing::warn!(%error, "streaming probe failed; using offline decode");
                self.stream_options = None;
                self.info.native_streaming = false;
            }
        }
    }

    fn probe_silence(&mut self, stream_options: &StreamOptions) -> transcribe_cpp::Result<()> {
        let cancel = CancelToken::new();
        let silence = vec![0.0f32; STREAM_PREWARM_SAMPLES];
        self.with_stream(&[], None, &[], stream_options, &cancel, |stream| {
            stream.feed(&silence)?;
            stream.finalize().map(|_| ())
        })?
    }

    /// Runs a lightweight silent pass so macOS faults weights back into RAM
    /// while the user is speaking instead of after key-up.
    pub fn prewarm(&mut self, force: bool) -> Result<bool> {
        if !force && self.is_warm() {
            return Ok(false);
        }
        let started = Instant::now();
        let mut silence = vec![0.0f32; SAMPLE_RATE / 2];
        if self.info.architecture == "parakeet" {
            silence.resize(MIN_PARAKEET_SAMPLES, 0.0);
        }
        let options = self.base_options.clone();
        match self.run_raw(&silence, &options, None, RunKind::Warmup) {
            Ok(_) => {}
            Err(transcribe_cpp::Error::OutputTruncated { .. }) => {
                // Model ran the full graph on silence (common on Qwen3-ASR); it is warm.
            }
            Err(error) => return Err(error.into()),
        }
        tracing::info!(
            prewarm_ms = started.elapsed().as_millis(),
            "prewarmed GGUF speech model"
        );
        Ok(true)
    }

    /// Runs `drive` against a native `transcribe_cpp::Stream`, then immediately
    /// drops the `Session` so streaming scratch buffers are freed.
    pub fn with_stream<R>(
        &mut self,
        languages: &[String],
        prompt: Option<&str>,
        vocabulary: &[String],
        stream_options: &StreamOptions,
        cancel: &CancelToken,
        drive: impl FnOnce(&mut Stream<'_>) -> R,
    ) -> transcribe_cpp::Result<R> {
        let mut session = match self.session.take() {
            Some(s) => s,
            None => self.model.session_with(&self.session_options)?,
        };
        session.set_cancel_token(cancel);
        let run_opts = self.build_run_options(languages, prompt, vocabulary, true);
        let result = session
            .stream(&run_opts, stream_options)
            .map(|mut stream| drive(&mut stream));
        drop(session);
        if result.is_ok() {
            self.last_run = Some(Instant::now());
        }
        self.session = self.model.session_with(&self.session_options).ok();
        result
    }

    /// Transcribes a whole clip (automatically splitting clips longer than
    /// `max_chunk_samples` at quiet pause boundaries).
    pub fn transcribe_offline(
        &mut self,
        samples: &[f32],
        languages: &[String],
        prompt: Option<&str>,
        vocabulary: &[String],
        cancel: Option<&CancelToken>,
    ) -> Result<String> {
        Ok(self
            .transcribe_offline_detailed(
                samples,
                languages,
                prompt,
                vocabulary,
                cancel,
                OfflineOptions::default(),
            )?
            .text)
    }

    /// Transcribes a whole clip and optionally returns word timing data.
    pub fn transcribe_offline_detailed(
        &mut self,
        samples: &[f32],
        languages: &[String],
        prompt: Option<&str>,
        vocabulary: &[String],
        cancel: Option<&CancelToken>,
        offline: OfflineOptions,
    ) -> Result<OfflineOutput> {
        self.transcribe_offline_with(
            samples,
            languages,
            prompt,
            vocabulary,
            cancel,
            offline,
            |session, audio, options| session.run_raw(audio, options, cancel, RunKind::Transcript),
        )
    }

    fn transcribe_offline_with(
        &mut self,
        samples: &[f32],
        languages: &[String],
        prompt: Option<&str>,
        vocabulary: &[String],
        cancel: Option<&CancelToken>,
        offline: OfflineOptions,
        mut decode: impl FnMut(&mut Self, &[f32], &RunOptions) -> transcribe_cpp::Result<Transcript>,
    ) -> Result<OfflineOutput> {
        if samples.is_empty() {
            return Ok(OfflineOutput::default());
        }
        let mut run_opts = self.build_run_options(languages, prompt, vocabulary, false);
        let include_ln_post = offline.include_ln_post;
        if offline.only_my_languages {
            limit_languages(
                &mut run_opts,
                languages,
                &self.supported_languages,
                self.limit_mode,
                self.last_language.as_deref(),
            );
        }
        let native_timing = include_ln_post && self.info.architecture == "cohere_v2";
        if native_timing {
            run_opts.timestamps = TimestampKind::Word;
        }
        let ranges = chunk_ranges(samples, self.max_chunk_samples);
        let capture_ln = include_ln_post && self.info.architecture == "qwen3_asr";
        let mut parts = Vec::with_capacity(ranges.len());
        let mut detected_language = DetectedLanguage::default();
        let mut ln_post_frames = 0usize;
        let mut ln_post_dim = 0usize;
        let mut ln_post = Vec::new();
        let mut words = Vec::new();

        for range in ranges {
            if cancel.is_some_and(CancelToken::is_cancelled) {
                bail!("transcription cancelled");
            }
            let offset_ms = (range.start * 1000 / SAMPLE_RATE) as i64;
            let slice = &samples[range];
            let prepared = self.pad_clip(slice);
            let guard = capture_ln.then(LnPostCaptureGuard::start);
            let transcript =
                decode(self, &prepared, &run_opts).context("offline transcription failed")?;
            let (mut transcript, applied_vocabulary) =
                if is_vocabulary_echo(&transcript.text, vocabulary) {
                    let mut retry_opts = self.build_run_options(languages, prompt, &[], false);
                    retry_opts.timestamps = run_opts.timestamps;
                    retry_opts
                        .allowed_languages
                        .clone_from(&run_opts.allowed_languages);
                    retry_opts
                        .fallback_language
                        .clone_from(&run_opts.fallback_language);
                    (
                        decode(self, &prepared, &retry_opts)
                            .context("offline transcription retry failed")?,
                        &[][..],
                    )
                } else {
                    (transcript, vocabulary)
                };
            // Some Rumble tokenizers share the first token of language names.
            // transcribe.cpp then declines to apply the list. Only pay for a
            // second decode if the unrestricted pick actually needs correcting.
            if let (Some(allowed), Some(fallback)) =
                (&run_opts.allowed_languages, &run_opts.fallback_language)
                && !transcript.text.trim().is_empty()
                && !transcript
                    .language
                    .as_ref()
                    .is_some_and(|l| allowed.contains(l))
            {
                let mut forced =
                    self.build_run_options(languages, prompt, applied_vocabulary, false);
                forced.language = Some(fallback.clone());
                forced.timestamps = run_opts.timestamps;
                transcript = decode(self, &prepared, &forced)
                    .context("restricted language transcription failed")?;
                transcript.language = Some(fallback.clone());
                transcript.language_fell_back = true;
            }
            let captured = guard.as_ref().map(LnPostCaptureGuard::take);
            drop(guard);
            let text = clean_transcript(&transcript.text, applied_vocabulary);
            if !text.is_empty() {
                if let (Some(allowed), Some(lang)) =
                    (&run_opts.allowed_languages, &transcript.language)
                    && !transcript.language_fell_back
                    && allowed.contains(lang)
                {
                    self.last_language = Some(lang.clone());
                    run_opts.fallback_language = Some(lang.clone());
                }
                // A forced prefix is an instruction, never evidence for cleanup rules.
                detected_language.observe(if transcript.language_fell_back {
                    None
                } else {
                    transcript.language
                });
            }
            if let Some((f, d, data)) = captured
                && f > 0
                && d > 0
                && data.len() == f * d
            {
                if ln_post_dim == 0 {
                    ln_post_dim = d;
                }
                if ln_post_dim == d {
                    ln_post_frames += f;
                    ln_post.extend_from_slice(&data);
                }
            }
            if !text.is_empty() {
                if native_timing {
                    words.extend(transcript.words.iter().map(|word| TimedWord {
                        text: word.text.trim().to_owned(),
                        start_ms: offset_ms + word.t0_ms,
                        end_ms: offset_ms + word.t1_ms,
                    }));
                }
                parts.push(text);
            }
        }
        Ok(OfflineOutput {
            text: crate::cjk_spacing::tidy(&parts.join(" ")),
            language: detected_language.consensus(),
            words,
            ln_post_frames,
            ln_post_dim,
            ln_post,
        })
    }

    fn pad_clip<'a>(&self, samples: &'a [f32]) -> Cow<'a, [f32]> {
        if self.info.architecture != "parakeet" {
            return Cow::Borrowed(samples);
        }
        let target_len = (samples.len() + PARAKEET_TRAILING_SILENCE).max(MIN_PARAKEET_SAMPLES);
        let mut out = Vec::with_capacity(target_len);
        out.extend_from_slice(samples);
        out.resize(target_len, 0.0);
        Cow::Owned(out)
    }

    fn build_run_options(
        &self,
        languages: &[String],
        prompt: Option<&str>,
        vocabulary: &[String],
        is_stream: bool,
    ) -> RunOptions {
        let mut opts = self.base_options.clone();
        let filtered_languages: Vec<&str> = languages
            .iter()
            .map(String::as_str)
            .map(str::trim)
            .filter(|l| !l.is_empty() && !l.eq_ignore_ascii_case("auto"))
            .collect();

        if self.info.architecture == "qwen3_asr" {
            // Leave `opts.language` unset for Qwen3-ASR / Rumble-2-Flash so the
            // model supports every language (and multi-language switching) via
            // its system prompt instead of being gated by a hardcoded language list.
            let max_chars = match self.vocabulary_slot {
                VocabularySlot::Prompt(limit) => limit,
                _ => 1_200,
            };
            if let Some(combined) = build_qwen3_prompt(
                &filtered_languages,
                prompt,
                vocabulary,
                is_stream,
                max_chars,
            ) {
                opts.prompt = Some(combined);
            }
            return opts;
        }

        if filtered_languages.len() == 1 {
            opts.language = Some(filtered_languages[0].to_string());
        }
        if vocabulary.is_empty() {
            if let Some(extra) = prompt.map(str::trim).filter(|p| !p.is_empty())
                && matches!(self.vocabulary_slot, VocabularySlot::Prompt(_))
                && !is_stream
            {
                opts.prompt = Some(extra.to_string());
            }
            return opts;
        }
        match self.vocabulary_slot {
            VocabularySlot::Bias => {
                opts.vocabulary = vocabulary.to_vec();
            }
            VocabularySlot::Prompt(max_chars) if !is_stream => {
                let vocab = format_vocabulary_prompt(vocabulary, max_chars);
                let combined = match prompt.map(str::trim).filter(|p| !p.is_empty()) {
                    Some(extra) if !vocab.is_empty() => format!("{extra}\n{vocab}"),
                    Some(extra) => extra.to_string(),
                    None => vocab,
                };
                if !combined.is_empty() {
                    opts.prompt = Some(combined);
                }
            }
            _ => {}
        }
        opts
    }

    fn run_raw(
        &mut self,
        samples: &[f32],
        options: &RunOptions,
        cancel: Option<&CancelToken>,
        kind: RunKind,
    ) -> transcribe_cpp::Result<Transcript> {
        let mut session = match self.session.take() {
            Some(s) => s,
            None => self.model.session_with(&self.session_options)?,
        };
        if let Some(token) = cancel {
            session.set_cancel_token(token);
        }
        let effective = if kind == RunKind::Warmup {
            Cow::Owned(RunOptions {
                prompt: None,
                vocabulary: Vec::new(),
                family: None,
                ..options.clone()
            })
        } else {
            Cow::Borrowed(options)
        };

        let raw_result = session.run(samples, &effective);
        // Drop used session immediately so Metal/Vulkan scratch pools return to OS.
        drop(session);

        // Match Hex's `keep_repetition_partial` practice: transcribe-cpp 0.4 stops a
        // looping or capped decoder and returns the clean prefix inside the error.
        // Keep that transcript so noisy/dense meeting blocks never 500 or trigger PyTorch.
        let result = match kind {
            RunKind::Transcript => keep_decoder_partial(raw_result),
            RunKind::Warmup => raw_result,
        };

        if result.is_ok()
            || (kind == RunKind::Warmup
                && matches!(result, Err(transcribe_cpp::Error::OutputTruncated { .. })))
        {
            self.last_run = Some(Instant::now());
        }
        self.session = self.model.session_with(&self.session_options).ok();
        result
    }
}

fn keep_decoder_partial(
    result: transcribe_cpp::Result<Transcript>,
) -> transcribe_cpp::Result<Transcript> {
    match result {
        Err(transcribe_cpp::Error::OutputRepetition {
            partial: Some(partial),
            ..
        }) => {
            tracing::warn!("decoder stopped on repetition; keeping clean partial transcript");
            Ok(*partial)
        }
        Err(transcribe_cpp::Error::OutputTruncated {
            partial: Some(partial),
            ..
        }) => {
            tracing::warn!("decoder hit output token cap; keeping partial transcript");
            Ok(*partial)
        }
        other => other,
    }
}

fn preferred_backend() -> Backend {
    #[cfg(all(target_os = "windows", target_arch = "x86_64"))]
    if std::env::var_os("GGML_DISABLE_VULKAN").is_some() {
        return Backend::Cpu;
    }
    if let Ok(forced) = std::env::var("JARD_SPEECH_BACKEND") {
        match forced.to_ascii_lowercase().as_str() {
            "cpu" => return Backend::Cpu,
            "metal" => return Backend::Metal,
            "vulkan" => return Backend::Vulkan,
            _ => {}
        }
    }
    #[cfg(target_os = "macos")]
    {
        Backend::Metal
    }
    #[cfg(any(
        target_os = "linux",
        all(target_os = "windows", target_arch = "x86_64")
    ))]
    {
        Backend::Vulkan
    }
    #[cfg(not(any(
        target_os = "macos",
        target_os = "linux",
        all(target_os = "windows", target_arch = "x86_64")
    )))]
    {
        Backend::Cpu
    }
}

fn session_options_for(device_type: DeviceType) -> SessionOptions {
    match device_type {
        DeviceType::Gpu | DeviceType::Igpu => SessionOptions {
            n_threads: 1,
            ..Default::default()
        },
        _ => SessionOptions::default(),
    }
}

fn build_qwen3_prompt(
    languages: &[&str],
    prompt: Option<&str>,
    vocabulary: &[String],
    is_stream: bool,
    max_chars: usize,
) -> Option<String> {
    let mut out = String::new();
    if let Some(explicit) = prompt.filter(|p| !p.trim().is_empty()) {
        out.push_str(explicit);
    } else if !languages.is_empty() {
        out.push_str("\nExpected spoken languages: ");
        out.push_str(&languages.join(", "));
        out.push_str(". Transcribe speech in its original language.");
    }
    if !is_stream && !vocabulary.is_empty() {
        let mut kept: Vec<&str> = Vec::new();
        let mut used = out.len();
        for term in vocabulary {
            let trimmed = term.trim();
            if trimmed.is_empty() {
                continue;
            }
            // Account for JSON quotes + comma separator overhead.
            let extra = trimmed.len() + 4;
            if used + extra > max_chars && !kept.is_empty() {
                break;
            }
            used += extra;
            kept.push(trimmed);
        }
        if let Ok(serialized) = serde_json::to_string(&kept)
            && !kept.is_empty()
        {
            out.push_str("\nPossible names and terms in this audio: ");
            out.push_str(&serialized);
            out.push_str(". Use them only when spoken.");
        }
    }
    (!out.is_empty()).then_some(out)
}

fn format_vocabulary_prompt(terms: &[String], max_chars: usize) -> String {
    let mut out = String::new();
    for term in terms {
        let trimmed = term.trim();
        if trimmed.is_empty() {
            continue;
        }
        let sep = if out.is_empty() { "" } else { ", " };
        if out.len() + sep.len() + trimmed.len() > max_chars {
            break;
        }
        out.push_str(sep);
        out.push_str(trimmed);
    }
    out
}

fn strip_non_speech_tags(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(start) = rest.find("<non_speech>") {
        out.push_str(&rest[..start]);
        let after = &rest[start + "<non_speech>".len()..];
        if let Some(end) = after.find("</non_speech>") {
            rest = &after[end + "</non_speech>".len()..];
        } else {
            return out;
        }
    }
    out.push_str(rest);
    out
}

fn is_vocabulary_echo(text: &str, vocabulary: &[String]) -> bool {
    if vocabulary.len() < 2 {
        return false;
    }
    let stripped = strip_non_speech_tags(text);
    let trimmed = stripped.trim();
    if trimmed.is_empty() {
        return false;
    }
    let norm = |s: &str| {
        s.chars()
            .filter(|c| c.is_alphanumeric() || c.is_whitespace())
            .collect::<String>()
            .split_whitespace()
            .map(str::to_lowercase)
            .collect::<Vec<_>>()
    };
    let vocab_words = norm(&vocabulary.join(" "));
    vocab_words.len() >= 2 && norm(trimmed) == vocab_words
}

/// A mixed-language or unidentified chunk must never authorize monolingual
/// post-processing of an entire recording. Silence contributes no vote.
#[derive(Default)]
struct DetectedLanguage {
    first: Option<String>,
    uncertain: bool,
}

impl DetectedLanguage {
    fn observe(&mut self, language: Option<String>) {
        let Some(language) = language.filter(|s| !s.trim().is_empty()) else {
            self.uncertain = true;
            return;
        };
        if let Some(first) = &self.first {
            self.uncertain |= !first.eq_ignore_ascii_case(&language);
        } else {
            self.first = Some(language);
        }
    }

    fn consensus(self) -> Option<String> {
        self.first.filter(|_| !self.uncertain)
    }
}

/// Strips `<non_speech>...</non_speech>` spans, drops accidental vocabulary
/// echoes (when an autoregressive decoder repeats the vocabulary list verbatim
/// on short/quiet audio), and trims whitespace.
pub fn clean_transcript(text: &str, vocabulary: &[String]) -> String {
    let stripped = strip_non_speech_tags(text);
    let trimmed = stripped.trim();
    if trimmed.is_empty() || is_vocabulary_echo(trimmed, vocabulary) {
        return String::new();
    }
    trimmed.to_string()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    #[ignore = "requires a Cohere Transcribe 2 GGUF and a 16 kHz mono PCM16 speech WAV"]
    fn cohere_vocabulary_retry_uses_accepted_decode_timestamps() -> Result<()> {
        let model = PathBuf::from(
            std::env::var_os("JARO_COHERE_TEST_MODEL")
                .context("set JARO_COHERE_TEST_MODEL to the Cohere GGUF")?,
        );
        let wav = std::env::var_os("JARO_COHERE_TEST_WAV")
            .context("set JARO_COHERE_TEST_WAV to a short English speech WAV")?;
        let mut reader = hound::WavReader::open(wav)?;
        let spec = reader.spec();
        assert_eq!(
            (spec.sample_rate, spec.channels, spec.bits_per_sample),
            (16_000, 1, 16)
        );
        let audio = reader
            .samples::<i16>()
            .map(|sample| sample.map(|value| f32::from(value) / 32768.0))
            .collect::<std::result::Result<Vec<_>, _>>()?;
        let mut session = GgufSession::load(&model, false)?;
        assert_eq!(session.info.architecture, "cohere_v2");
        assert!(
            audio.len() < session.max_chunk_samples,
            "use a single short phrase"
        );
        let languages = ["en".to_owned()];
        let baseline = session.transcribe_offline_detailed(
            &audio,
            &languages,
            None,
            &[],
            None,
            OfflineOptions {
                include_ln_post: true,
                ..Default::default()
            },
        )?;
        assert!(
            baseline.words.len() >= 2,
            "the real model must recognize at least two timed words"
        );
        // Feed back the spoken words as vocabulary so the real first decode reliably triggers the echo guard.
        let vocabulary: Vec<String> = baseline
            .text
            .split_whitespace()
            .map(str::to_owned)
            .collect();
        let mut options_used = Vec::new();
        let output = session.transcribe_offline_with(
            &audio,
            &languages,
            None,
            &vocabulary,
            None,
            OfflineOptions {
                include_ln_post: true,
                ..Default::default()
            },
            |session, samples, options| {
                let mut transcript =
                    session.run_raw(samples, options, None, RunKind::Transcript)?;
                options_used.push(options.timestamps);
                if options_used.len() == 1 {
                    assert!(is_vocabulary_echo(&transcript.text, &vocabulary));
                    // Mark only the discarded pass so this test detects stale words even when the text is identical.
                    assert!(!transcript.words.is_empty());
                    for word in &mut transcript.words {
                        word.t0_ms += 60_000;
                        word.t1_ms += 60_000;
                    }
                }
                Ok(transcript)
            },
        )?;
        assert_eq!(options_used.len(), 2, "the test must exercise the retry");
        assert_eq!(output.text, baseline.text);
        assert_eq!(
            serde_json::to_value(&output.words)?,
            serde_json::to_value(&baseline.words)?
        );
        assert_eq!(options_used, [TimestampKind::Word, TimestampKind::Word]);
        Ok(())
    }

    #[test]
    fn language_limit_preserves_order_and_excludes_stale_fallbacks() {
        use transcribe_cpp::AllowedLanguages;
        let known = ["en", "es", "tl"].map(String::from);
        let selected = ["es-MX", "fil", "es", "unknown"].map(String::from);
        let mut opts = RunOptions::default();
        limit_languages(
            &mut opts,
            &selected,
            &known,
            AllowedLanguages::Pick,
            Some("en"),
        );
        assert_eq!(opts.allowed_languages.unwrap(), ["es", "tl"]);
        assert_eq!(opts.fallback_language.as_deref(), Some("es"));
        let mut opts = RunOptions::default();
        limit_languages(
            &mut opts,
            &selected,
            &known,
            AllowedLanguages::Pick,
            Some("fil"),
        );
        assert_eq!(opts.fallback_language.as_deref(), Some("tl"));
        let mut opts = RunOptions::default();
        limit_languages(&mut opts, &selected, &known, AllowedLanguages::Script, None);
        assert!(opts.fallback_language.is_none());
        assert!(opts.allowed_languages.is_some());
    }

    #[test]
    fn mixed_or_unknown_language_stays_unknown() {
        for other in [Some("fr"), None, Some("  ")] {
            let mut detected = DetectedLanguage::default();
            detected.observe(Some("en".into()));
            detected.observe(other.map(String::from));
            detected.observe(Some("en".into()));
            assert_eq!(detected.consensus(), None);
        }
        let mut detected = DetectedLanguage::default();
        detected.observe(Some("English".into()));
        detected.observe(Some("english".into()));
        assert_eq!(detected.consensus().as_deref(), Some("English"));
    }

    #[test]
    fn clean_transcript_drops_exact_vocabulary_echo() {
        let vocab = vec!["Jaro".into(), "Soundfolio".into(), "Parakeet".into()];
        assert_eq!(clean_transcript("Jaro, Soundfolio, Parakeet", &vocab), "");
        assert_eq!(
            clean_transcript("Hello from Jaro.", &vocab),
            "Hello from Jaro."
        );
    }

    #[test]
    fn clean_transcript_strips_non_speech_tags() {
        assert_eq!(
            clean_transcript("<non_speech>laughter</non_speech> שלום", &[]),
            "שלום"
        );
        assert_eq!(clean_transcript("<non_speech>cough</non_speech>", &[]), "");
    }

    #[test]
    fn qwen3_prompt_combines_languages_and_vocabulary() {
        let prompt = build_qwen3_prompt(
            &["Hebrew", "English"],
            None,
            &["Jaro".into(), "Rumble".into()],
            false,
            1_200,
        )
        .unwrap();
        assert!(prompt.contains("Expected spoken languages: Hebrew, English."));
        assert!(prompt.contains("Possible names and terms in this audio: [\"Jaro\",\"Rumble\"]."));

        let explicit = build_qwen3_prompt(
            &["he"],
            Some(
                "\nExpected spoken languages: Hebrew. Transcribe speech in its original language.",
            ),
            &[],
            false,
            1_200,
        )
        .unwrap();
        assert_eq!(
            explicit,
            "\nExpected spoken languages: Hebrew. Transcribe speech in its original language."
        );
    }

    #[test]
    fn vocabulary_prompt_respects_char_limit() {
        let terms = vec!["Alpha".into(), "Beta".into(), "Gamma".into()];
        assert_eq!(format_vocabulary_prompt(&terms, 12), "Alpha, Beta");
    }

    #[test]
    fn keep_decoder_partial_preserves_repetition_and_truncated_text() {
        let rep = keep_decoder_partial(Err(transcribe_cpp::Error::OutputRepetition {
            message: "loop".into(),
            partial: Some(Box::new(Transcript {
                text: "Clean prefix".into(),
                language: Some("en".into()),
                ..Default::default()
            })),
        }))
        .unwrap();
        assert_eq!(rep.text, "Clean prefix");
        assert_eq!(rep.language.as_deref(), Some("en"));

        let trunc = keep_decoder_partial(Err(transcribe_cpp::Error::OutputTruncated {
            message: "cap".into(),
            partial: Some(Box::new(Transcript {
                text: "Dense clip".into(),
                language: Some("he".into()),
                ..Default::default()
            })),
        }))
        .unwrap();
        assert_eq!(trunc.text, "Dense clip");
        assert_eq!(trunc.language.as_deref(), Some("he"));
    }
}
