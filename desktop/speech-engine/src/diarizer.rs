//! Native `ggml` (Metal/CPU) speaker diarization engine for `nvidia/Nemotron-3-Diarization`.
//!
//! Runs on its own dedicated single-owner worker thread so Metal diarization never blocks
//! live dictation streams, loads `nemotron3/model.safetensors` lazily (~130 ms, ~198 MB F16
//! on Metal), and automatically frees 100% of its GPU weights when idle or explicitly unloaded.

use std::collections::HashMap;
use std::ffi::{CStr, CString, c_char};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError, Sender};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use anyhow::{Context, Result, anyhow, bail};

const IDLE_POLL: Duration = Duration::from_secs(5);
const DEFAULT_IDLE_UNLOAD: Duration = Duration::from_secs(90);
const SESSION_IDLE_REAP: Duration = Duration::from_secs(3600);
pub const NUM_SPEAKERS: usize = 8;

#[repr(C)]
struct JaroNemotronModel {
    _private: [u8; 0],
}

#[repr(C)]
struct JaroNemotronSession {
    _private: [u8; 0],
}

unsafe extern "C" {
    fn jaro_nemotron_load(safetensors_path: *const c_char, use_metal: bool)
    -> *mut JaroNemotronModel;
    fn jaro_nemotron_device_name(model: *const JaroNemotronModel) -> *const c_char;
    fn jaro_nemotron_free(model: *mut JaroNemotronModel);
    fn jaro_nemotron_session_new(
        model: *const JaroNemotronModel,
        live: bool,
    ) -> *mut JaroNemotronSession;
    fn jaro_nemotron_session_free(session: *mut JaroNemotronSession);
    fn jaro_nemotron_session_push(
        session: *mut JaroNemotronSession,
        pcm: *const f32,
        n_samples: i32,
        offset: i64,
        has_offset: bool,
        final_chunk: bool,
    ) -> bool;
    fn jaro_nemotron_session_n_blocks(session: *const JaroNemotronSession) -> i32;
    fn jaro_nemotron_session_block_starts(session: *const JaroNemotronSession) -> *const i64;
    fn jaro_nemotron_session_block_lengths(session: *const JaroNemotronSession) -> *const i32;
    fn jaro_nemotron_session_probs(
        session: *const JaroNemotronSession,
        out_total_frames: *mut i32,
    ) -> *const f32;
}

#[derive(Clone, Debug)]
pub struct PushBlocks {
    pub block_starts: Vec<i64>,
    pub block_lengths: Vec<i32>,
    pub probs: Vec<f32>,
}

impl PushBlocks {
    /// Encode blocks as a compact little-endian binary payload:
    /// `[u32 n_blocks]` + `n_blocks * ([i64 start][i32 len])` + `[f32 probs (total_frames * 8)]`.
    pub fn encode_binary(&self) -> Vec<u8> {
        let n_blocks = self.block_starts.len();
        let mut out = Vec::with_capacity(
            4 + n_blocks * (8 + 4) + self.probs.len() * std::mem::size_of::<f32>(),
        );
        out.extend_from_slice(&(n_blocks as u32).to_le_bytes());
        for (&start, &len) in self.block_starts.iter().zip(self.block_lengths.iter()) {
            out.extend_from_slice(&start.to_le_bytes());
            out.extend_from_slice(&len.to_le_bytes());
        }
        for &value in &self.probs {
            out.extend_from_slice(&value.to_le_bytes());
        }
        out
    }
}

enum Command {
    Load {
        model_path: PathBuf,
        reply: Sender<Result<String>>,
    },
    CreateSession {
        id: u64,
        model_path: PathBuf,
        live: bool,
        reply: Sender<Result<String>>,
    },
    Push {
        id: u64,
        pcm: Vec<f32>,
        offset: Option<i64>,
        final_chunk: bool,
        reply: Sender<Result<PushBlocks>>,
    },
    DropSession {
        id: u64,
        reply: Sender<bool>,
    },
    Unload {
        reply: Sender<bool>,
    },
    Shutdown,
}

pub struct DiarizerEngine {
    commands: Sender<Command>,
    next_session_id: AtomicU64,
    loaded: Arc<AtomicBool>,
    worker: Option<JoinHandle<()>>,
}

impl DiarizerEngine {
    pub fn start() -> Result<Self> {
        let loaded = Arc::new(AtomicBool::new(false));
        let (tx, rx) = mpsc::channel();
        let worker_loaded = loaded.clone();
        let worker = thread::Builder::new()
            .name("jaro-diarizer-worker".into())
            .spawn(move || {
                let mut state = Worker::new(worker_loaded);
                state.run(rx);
            })?;
        Ok(Self {
            commands: tx,
            next_session_id: AtomicU64::new(1),
            loaded,
            worker: Some(worker),
        })
    }

    pub fn is_loaded(&self) -> bool {
        self.loaded.load(Ordering::Acquire)
    }

    pub fn load(&self, model_path: PathBuf) -> Result<String> {
        let (tx, rx) = mpsc::channel();
        self.commands
            .send(Command::Load {
                model_path,
                reply: tx,
            })
            .map_err(|_| anyhow!("diarizer worker stopped"))?;
        rx.recv()
            .map_err(|_| anyhow!("diarizer worker disconnected"))?
    }

    pub fn create_session(&self, model_path: PathBuf, live: bool) -> Result<(u64, String)> {
        let id = self.next_session_id.fetch_add(1, Ordering::AcqRel);
        let (tx, rx) = mpsc::channel();
        self.commands
            .send(Command::CreateSession {
                id,
                model_path,
                live,
                reply: tx,
            })
            .map_err(|_| anyhow!("diarizer worker stopped"))?;
        let device = rx
            .recv()
            .map_err(|_| anyhow!("diarizer worker disconnected"))??;
        Ok((id, device))
    }

    pub fn push(
        &self,
        id: u64,
        pcm: Vec<f32>,
        offset: Option<i64>,
        final_chunk: bool,
    ) -> Result<PushBlocks> {
        let (tx, rx) = mpsc::channel();
        self.commands
            .send(Command::Push {
                id,
                pcm,
                offset,
                final_chunk,
                reply: tx,
            })
            .map_err(|_| anyhow!("diarizer worker stopped"))?;
        rx.recv()
            .map_err(|_| anyhow!("diarizer worker disconnected"))?
    }

    pub fn drop_session(&self, id: u64) -> bool {
        let (tx, rx) = mpsc::channel();
        if self
            .commands
            .send(Command::DropSession { id, reply: tx })
            .is_err()
        {
            return false;
        }
        rx.recv().unwrap_or(false)
    }

    pub fn unload(&self) -> bool {
        let (tx, rx) = mpsc::channel();
        if self.commands.send(Command::Unload { reply: tx }).is_err() {
            return false;
        }
        rx.recv().unwrap_or(false)
    }
}

impl Drop for DiarizerEngine {
    fn drop(&mut self) {
        let _ = self.commands.send(Command::Shutdown);
        if let Some(worker) = self.worker.take() {
            let _ = worker.join();
        }
    }
}

struct LoadedModel {
    path: PathBuf,
    device: String,
    ptr: *mut JaroNemotronModel,
}

impl LoadedModel {
    fn load(path: &Path) -> Result<Self> {
        if !path.is_file() {
            bail!("Nemotron-3 model file not found: {}", path.display());
        }
        let c_path = CString::new(path.to_string_lossy().as_bytes())
            .with_context(|| format!("invalid model path {}", path.display()))?;
        let forced_cpu = std::env::var("JARD_SPEECH_BACKEND")
            .ok()
            .is_some_and(|v| v.eq_ignore_ascii_case("cpu"));
        let use_metal = cfg!(target_os = "macos") && !forced_cpu;
        let ptr = unsafe { jaro_nemotron_load(c_path.as_ptr(), use_metal) };
        if ptr.is_null() {
            bail!("failed to load Nemotron-3 model from {}", path.display());
        }
        let device = unsafe {
            let raw = jaro_nemotron_device_name(ptr);
            if raw.is_null() {
                String::new()
            } else {
                CStr::from_ptr(raw).to_string_lossy().into_owned()
            }
        };
        tracing::info!(path = %path.display(), %device, "loaded native Nemotron-3 diarizer");
        Ok(Self {
            path: path.to_path_buf(),
            device,
            ptr,
        })
    }
}

impl Drop for LoadedModel {
    fn drop(&mut self) {
        if !self.ptr.is_null() {
            unsafe { jaro_nemotron_free(self.ptr) };
            self.ptr = std::ptr::null_mut();
        }
    }
}

struct ActiveSession {
    ptr: *mut JaroNemotronSession,
    last_activity: Instant,
}

impl ActiveSession {
    fn new(model: &LoadedModel, live: bool) -> Result<Self> {
        let ptr = unsafe { jaro_nemotron_session_new(model.ptr, live) };
        if ptr.is_null() {
            bail!("failed to create Nemotron-3 diarizer session");
        }
        Ok(Self {
            ptr,
            last_activity: Instant::now(),
        })
    }

    fn push(&mut self, pcm: &[f32], offset: Option<i64>, final_chunk: bool) -> Result<PushBlocks> {
        self.last_activity = Instant::now();
        let n_samples = i32::try_from(pcm.len()).context("PCM chunk exceeds i32 length")?;
        let ptr = if pcm.is_empty() {
            std::ptr::null()
        } else {
            pcm.as_ptr()
        };
        let (off, has_off) = match offset {
            Some(v) => (v, true),
            None => (0, false),
        };
        let ok = unsafe {
            jaro_nemotron_session_push(self.ptr, ptr, n_samples, off, has_off, final_chunk)
        };
        if !ok {
            bail!("Nemotron-3 diarizer push failed");
        }
        let n_blocks = unsafe { jaro_nemotron_session_n_blocks(self.ptr) };
        if n_blocks <= 0 {
            return Ok(PushBlocks {
                block_starts: Vec::new(),
                block_lengths: Vec::new(),
                probs: Vec::new(),
            });
        }
        let n_blocks = n_blocks as usize;
        let starts_ptr = unsafe { jaro_nemotron_session_block_starts(self.ptr) };
        let lengths_ptr = unsafe { jaro_nemotron_session_block_lengths(self.ptr) };
        let mut total_frames: i32 = 0;
        let probs_ptr = unsafe { jaro_nemotron_session_probs(self.ptr, &mut total_frames) };
        let block_starts = if starts_ptr.is_null() {
            Vec::new()
        } else {
            unsafe { std::slice::from_raw_parts(starts_ptr, n_blocks) }.to_vec()
        };
        let block_lengths = if lengths_ptr.is_null() {
            Vec::new()
        } else {
            unsafe { std::slice::from_raw_parts(lengths_ptr, n_blocks) }.to_vec()
        };
        let probs = if probs_ptr.is_null() || total_frames <= 0 {
            Vec::new()
        } else {
            unsafe { std::slice::from_raw_parts(probs_ptr, (total_frames as usize) * NUM_SPEAKERS) }
                .to_vec()
        };
        Ok(PushBlocks {
            block_starts,
            block_lengths,
            probs,
        })
    }
}

impl Drop for ActiveSession {
    fn drop(&mut self) {
        if !self.ptr.is_null() {
            unsafe { jaro_nemotron_session_free(self.ptr) };
            self.ptr = std::ptr::null_mut();
        }
    }
}

struct Worker {
    model: Option<LoadedModel>,
    sessions: HashMap<u64, ActiveSession>,
    idle_since: Instant,
    loaded_flag: Arc<AtomicBool>,
}

impl Worker {
    fn new(loaded_flag: Arc<AtomicBool>) -> Self {
        Self {
            model: None,
            sessions: HashMap::new(),
            idle_since: Instant::now(),
            loaded_flag,
        }
    }

    fn run(&mut self, rx: Receiver<Command>) {
        loop {
            let cmd = match rx.recv_timeout(IDLE_POLL) {
                Ok(cmd) => cmd,
                Err(RecvTimeoutError::Timeout) => {
                    self.reap_and_unload_if_idle();
                    continue;
                }
                Err(RecvTimeoutError::Disconnected) => break,
            };

            match cmd {
                Command::Shutdown => break,
                Command::Load { model_path, reply } => {
                    let result = self.ensure_model(&model_path).map(|m| m.device.clone());
                    self.idle_since = Instant::now();
                    let _ = reply.send(result);
                }
                Command::CreateSession {
                    id,
                    model_path,
                    live,
                    reply,
                } => {
                    let result = self.ensure_model(&model_path).and_then(|model| {
                        let device = model.device.clone();
                        let session = ActiveSession::new(model, live)?;
                        Ok((session, device))
                    });
                    match result {
                        Ok((session, device)) => {
                            self.sessions.insert(id, session);
                            self.idle_since = Instant::now();
                            let _ = reply.send(Ok(device));
                        }
                        Err(err) => {
                            let _ = reply.send(Err(err));
                        }
                    }
                }
                Command::Push {
                    id,
                    pcm,
                    offset,
                    final_chunk,
                    reply,
                } => {
                    let result = match self.sessions.get_mut(&id) {
                        Some(session) => session.push(&pcm, offset, final_chunk),
                        None => Err(anyhow!("diarizer-session-not-found")),
                    };
                    self.idle_since = Instant::now();
                    let _ = reply.send(result);
                }
                Command::DropSession { id, reply } => {
                    let removed = self.sessions.remove(&id).is_some();
                    self.idle_since = Instant::now();
                    let _ = reply.send(removed);
                }
                Command::Unload { reply } => {
                    let unloaded = if self.sessions.is_empty() && self.model.is_some() {
                        self.unload_model();
                        true
                    } else {
                        false
                    };
                    let _ = reply.send(unloaded);
                }
            }
        }

        // Always drop every session BEFORE freeing the model so Metal schedulers free cleanly.
        self.sessions.clear();
        self.unload_model();
    }

    fn ensure_model(&mut self, model_path: &Path) -> Result<&LoadedModel> {
        let same_model = self
            .model
            .as_ref()
            .is_some_and(|loaded| loaded.path == model_path);
        if !same_model {
            if !self.sessions.is_empty() {
                bail!("cannot switch diarizer model while sessions are active");
            }
            self.unload_model();
            let loaded = LoadedModel::load(model_path)?;
            self.model = Some(loaded);
            self.loaded_flag.store(true, Ordering::Release);
        }
        Ok(self.model.as_ref().expect("model just loaded"))
    }

    fn unload_model(&mut self) {
        if self.model.take().is_some() {
            self.loaded_flag.store(false, Ordering::Release);
            tracing::info!("unloaded native Nemotron-3 diarizer to reclaim Metal RAM");
        }
    }

    fn reap_and_unload_if_idle(&mut self) {
        if !self.sessions.is_empty() {
            let before = self.sessions.len();
            self.sessions
                .retain(|_, s| s.last_activity.elapsed() < SESSION_IDLE_REAP);
            if self.sessions.len() < before {
                tracing::warn!(
                    reaped = before - self.sessions.len(),
                    "reaped abandoned Nemotron-3 diarizer sessions"
                );
                self.idle_since = Instant::now();
            }
        }
        if self.sessions.is_empty()
            && self.model.is_some()
            && self.idle_since.elapsed() >= DEFAULT_IDLE_UNLOAD
        {
            self.unload_model();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn encode_binary_packs_headers_and_probabilities() {
        let blocks = PushBlocks {
            block_starts: vec![0, 72],
            block_lengths: vec![1, 1],
            probs: vec![
                0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2, 0.1,
            ],
        };
        let bytes = blocks.encode_binary();
        assert_eq!(bytes.len(), 4 + 2 * 12 + 16 * 4);
        assert_eq!(u32::from_le_bytes(bytes[0..4].try_into().unwrap()), 2);
        assert_eq!(i64::from_le_bytes(bytes[4..12].try_into().unwrap()), 0);
        assert_eq!(i32::from_le_bytes(bytes[12..16].try_into().unwrap()), 1);
        assert_eq!(i64::from_le_bytes(bytes[16..24].try_into().unwrap()), 72);
        assert_eq!(i32::from_le_bytes(bytes[24..28].try_into().unwrap()), 1);
        let first_prob = f32::from_le_bytes(bytes[28..32].try_into().unwrap());
        assert!((first_prob - 0.1).abs() < 1e-6);
    }
}
