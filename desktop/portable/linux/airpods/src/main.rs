// Derived from Hex by Christopher Langton. MIT. See licenses/Christopher-Langton-MIT.txt.
//! One isolated, time-bounded direct dictation. No idle listener or device discovery.
mod aap;
mod att;
mod audio;
mod decode;
mod doap;
#[cfg(test)]
mod fixture;
mod l2cap;
mod session;
mod worker;
use audio::CaptureInstant;
use l2cap::Channel;
use std::{
    io::{self, Read, Write},
    sync::{
        atomic::{AtomicBool, Ordering},
        mpsc,
    },
    thread,
    time::{Duration, Instant},
};
#[cfg(test)]
use {l2cap::DialError, std::sync::Arc};
/// Bluetooth MAC address stored in canonical display order (`AA:BB:CC:DD:EE:FF`).
#[derive(Clone, Copy, Debug, Eq, Ord, PartialEq, PartialOrd, Hash)]
pub(crate) struct BdAddr(pub [u8; 6]);

impl BdAddr {
    pub fn parse(text: &str) -> Option<Self> {
        let mut out = [0_u8; 6];
        let mut parts = text.trim().split([':', '_']);
        for slot in &mut out {
            let part = parts.next().filter(|p| p.len() == 2)?;
            *slot = u8::from_str_radix(part, 16).ok()?;
        }
        parts.next().is_none().then_some(Self(out))
    }

    /// Kernel `sockaddr_l2.l2_bdaddr` uses reversed little-endian HCI byte order.
    pub fn to_hci_le(self) -> [u8; 6] {
        let [a, b, c, d, e, f] = self.0;
        [f, e, d, c, b, a]
    }
}

#[cfg(test)]
impl BdAddr {
    pub fn underscore_id(self) -> String {
        let [a, b, c, d, e, f] = self.0;
        format!("{a:02X}_{b:02X}_{c:02X}_{d:02X}_{e:02X}_{f:02X}")
    }
}

#[cfg(test)]
use std::fmt;
#[cfg(test)]
impl fmt::Display for BdAddr {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let [a, b, c, d, e, d5] = self.0;
        write!(f, "{a:02X}:{b:02X}:{c:02X}:{d:02X}:{e:02X}:{d5:02X}")
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub(crate) struct TargetDevice {
    pub address: BdAddr,
    pub alias: String,
    pub label: String,
}

impl TargetDevice {
    pub fn new(address: BdAddr, raw_alias: &str) -> Self {
        let trimmed = raw_alias.trim();
        let alias = if trimmed.is_empty() {
            "AirPods".to_owned()
        } else {
            trimmed.to_owned()
        };
        let label = if alias.contains("(AirPods Direct)") {
            alias.clone()
        } else {
            format!("{alias} (AirPods Direct)")
        };
        Self {
            address,
            alias,
            label,
        }
    }
}
#[derive(Clone, Debug, Default, Eq, PartialEq)]
struct ServiceSnapshot {
    pub connected: Option<TargetDevice>,
    pub armed: bool,
    pub parked: bool,
}

impl ServiceSnapshot {
    pub const EMPTY: Self = Self {
        connected: None,
        armed: false,
        parked: false,
    };
}

#[cfg(test)]
type Dialer =
    Arc<dyn Fn(TargetDevice) -> std::result::Result<(Channel, Channel), DialError> + Send + Sync>;

enum Connector {
    Live,
    #[cfg(test)]
    Mock(Dialer),
}

enum Command {
    Start(TargetDevice),
    Stop,
    Shutdown,
}
static STOP: AtomicBool = AtomicBool::new(false);
extern "C" fn stop(_: i32) {
    STOP.store(true, Ordering::Relaxed);
}

struct Take {
    commands: mpsc::Sender<Command>,
    wake: Channel,
    chunks: mpsc::Receiver<(Vec<f32>, CaptureInstant)>,
    worker: thread::JoinHandle<()>,
}
impl Take {
    fn start(target: TargetDevice, connector: Connector) -> io::Result<Self> {
        let (wake, receiver) = Channel::pair()?;
        let (commands, rx) = mpsc::channel();
        let (output, chunks) = mpsc::sync_channel(32);
        let worker =
            thread::spawn(move || worker::run_worker(rx, receiver, connector, Some(output)));
        let take = Self {
            commands,
            wake,
            chunks,
            worker,
        };
        take.send(Command::Start(target));
        Ok(take)
    }
    fn send(&self, cmd: Command) {
        if self.commands.send(cmd).is_ok() {
            let _ = self.wake.send(&[1]);
        }
    }
    fn finish(self) {
        self.send(Command::Stop);
        // Give the headset a chance to acknowledge Stop before closing the link.
        thread::sleep(Duration::from_millis(80));
        self.send(Command::Shutdown);
        let _ = self.worker.join();
    }
}

fn capture(addr: BdAddr) -> io::Result<bool> {
    let start = Instant::now();
    let pressed = CaptureInstant::now();
    let take = Take::start(TargetDevice::new(addr, "AirPods"), Connector::Live)?;
    let mut deadline = start + Duration::from_millis(1800);
    let mut first = true;
    let mut bytes = Vec::with_capacity(320 * 2);
    let mut pipe = io::stdout().lock();
    while !STOP.load(Ordering::Relaxed)
        && Instant::now() < deadline
        && start.elapsed() < Duration::from_secs(120)
    {
        let (samples, through) = match take.chunks.recv_timeout(Duration::from_millis(40)) {
            Ok(pair) => pair,
            Err(mpsc::RecvTimeoutError::Timeout) => continue,
            Err(_) => break,
        };
        let skip = if first {
            let since_press = through.checked_duration_since(pressed).unwrap_or_default();
            samples
                .len()
                .saturating_sub((since_press.as_secs_f64() * 16000.0) as usize)
        } else {
            0
        };
        bytes.clear();
        for s in &samples[skip..] {
            bytes.extend_from_slice(&((s * 32768.0).round() as i16).to_le_bytes());
        }
        if bytes.is_empty() {
            continue;
        }
        if pipe.write_all(&bytes).and_then(|_| pipe.flush()).is_err() {
            break;
        }
        first = false;
        deadline = Instant::now() + Duration::from_secs(2);
    }
    take.finish();
    Ok(!first)
}
fn main() -> io::Result<()> {
    // The handler only sets a lock-free flag. The worker owns protocol shutdown.
    unsafe {
        libc::signal(libc::SIGTERM, stop as *const () as libc::sighandler_t);
    }
    let mut bytes = [0u8; 17];
    io::stdin().read_exact(&mut bytes)?;
    let addr = std::str::from_utf8(&bytes)
        .ok()
        .and_then(BdAddr::parse)
        .ok_or(io::ErrorKind::InvalidInput)?;
    if !capture(addr)? {
        return Err(io::ErrorKind::NotConnected.into());
    }
    Ok(())
}
